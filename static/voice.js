/* 🎙️ קול בוואטסאפ (28/12/2026, אסי: "אנחנו הרבה בנהיגה") — הקראה, הכתבה ומצב נהיגה.
   נטען אחרי הסקריפט הראשי של index.html ומשתמש בעוזרים שלו (S, api, authH, fetchT, escW, icoI, toast).
   בלי מפתח בשרת (voice/config → ready:false) שום כפתור לא מוצג.

   כללים שלא לשבור:
   - הודעה במצב נהיגה נשלחת רק אחרי שהקראנו את התשובה וקיבלנו "שלח" מפורש (קול או כפתור).
   - המיקרופון סגור בזמן הקראה — אחרת המערכת שומעת את עצמה.
   - טקסט שהוכתב לשיחה אחת לא עובר לשיחה אחרת. */
Object.assign(_IPATHS,{
  mic:'<path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="22"/>',
  stop:'<rect x="6" y="6" width="12" height="12" rx="2" fill="currentColor"/>',
  volume:'<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.5 8.5a5 5 0 0 1 0 7"/><path d="M19 5a10 10 0 0 1 0 14"/>',
  car:'<path d="M19 17h2c.6 0 1-.4 1-1v-3c0-.9-.7-1.7-1.5-1.9C18.700 10.600 16 10 16 10s-1.300-1.400-2.200-2.300c-.5-.4-1.100-.7-1.800-.7H5c-.6 0-1.100.4-1.400.9l-1.400 2.900A3.700 3.700 0 0 0 2 12v4c0 .6.400 1 1 1h2"/><circle cx="7" cy="17" r="2"/><path d="M9 17h6"/><circle cx="17" cy="17" r="2"/>',
});

const VX={ready:false, voices:[], def:'', tr:{}, playId:null, rec:null, au:null, ctx:null};
const VX_BASE='/api/admin/wa/voice/';
const vxPref=(k,d)=>{ try{ return localStorage.getItem('tr_vx_'+k)||d; }catch(e){ return d; } };
const vxSetPref=(k,v)=>{ try{ localStorage.setItem('tr_vx_'+k,v); }catch(e){} };

async function vxInit(){
  if(VX._init) return; VX._init=true;
  try{ const r=await api(VX_BASE+'config'); VX.ready=!!r.ready; VX.voices=r.voices||[]; VX.def=r.default_voice||''; }
  catch(e){ VX._init=false; return; }
  if(VX.ready&&S.view==='admin'&&S.adminTab==='wa') renderWa();
}

// שגיאות של api()/fetch באנגלית ("http 502", "Failed to fetch") → סיבה מהשרת או ניסוח שלנו
function vxErr(e,dflt){ return (e&&e.detail)||(e&&/[\u05d0-\u05ea]/.test(e.message||'')?e.message:'')||(e&&!e.status&&navigator.onLine===false?'אין חיבור לרשת':dflt); }

/* ── שמע ── */
// אייפון מנגן רק אלמנט שהופעל בתוך לחיצה — לכן אלמנט אחד קבוע, שנפתח בלחיצה הראשונה.
const VX_SILENT='data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQAAAAA=';
function vxUnlock(){
  if(!VX.au){ VX.au=new Audio(); VX.au.setAttribute('playsinline',''); }
  if(!VX.unlocked){ VX.unlocked=true; VX.au.src=VX_SILENT; VX.au.play().catch(()=>{ VX.unlocked=false; }); }
  if(!VX.ctx){ const C=window.AudioContext||window.webkitAudioContext; if(C) VX.ctx=new C(); }
  if(VX.ctx&&VX.ctx.state!=='running') VX.ctx.resume().catch(()=>{});
}
function vxRoute(t){ try{ if(navigator.audioSession) navigator.audioSession.type=t; }catch(e){} }
function vxHush(){ if(VX.au) VX.au.pause(); if(VX._endPlay) VX._endPlay(false); }   // end() עצמו מאפס את _endPlay — לא לאפס לפניו, ההבטחה לא תיסגר
// true = נוגן עד הסוף · false = נעצר באמצע · זורק = לא ניתן לנגן
function vxPlay(url){
  vxHush(); vxRoute('playback');
  return new Promise((ok,no)=>{
    const a=VX.au, end=v=>{ if(VX._endPlay!==end) return; VX._endPlay=null; a.onended=a.onerror=null; ok(v); };
    VX._endPlay=end;
    const bad=()=>{ if(VX._endPlay!==end) return; VX._endPlay=null; a.onended=a.onerror=null; no(new Error('ההקלטה לא מתנגנת בדפדפן הזה')); };
    a.onended=()=>end(true); a.onerror=bad; a.src=url; a.play().catch(bad);
  });
}
async function vxFetchSpeech(text){
  const r=await fetchT(VX_BASE+'speak',{method:'POST',headers:authH({'Content-Type':'application/json'}),
    body:JSON.stringify({text,voice:vxPref('voice',VX.def),speed:Number(vxPref('speed','1'))||1})},60000);
  if(r.status===204) return null;
  if(!r.ok){ let d=''; try{ d=(await r.json()).detail; }catch(e){} throw new Error(d||'ההקראה נכשלה'); }
  return r.blob();
}
async function vxSay(text){
  const tk=VX._sayTk={}; const b=await vxFetchSpeech(text);
  if(VX._sayTk!==tk) return false;                 // נעצר בזמן שההקלטה נטענה
  if(!b) return true;
  const u=URL.createObjectURL(b);
  try{ return await vxPlay(u); } finally{ URL.revokeObjectURL(u); }
}
function vxStopSay(){ VX._sayTk=null; vxHush(); }
function vxBeep(f,ms){
  const c=VX.ctx; if(!c||c.state!=='running') return;
  const o=c.createOscillator(), g=c.createGain(), t=c.currentTime; o.frequency.value=f||880; g.gain.setValueAtTime(.18,t);
  g.gain.exponentialRampToValueAtTime(.001,t+(ms||160)/1000); o.connect(g); g.connect(c.destination); o.start(); o.stop(t+(ms||160)/1000);
}

/* ── הקשבה חיה ──
   opts: onText(text) · silence: מ"ש שקט אחרי דיבור שמסיימים · noSpeech: מ"ש בלי דיבור שמוותרים · quick: לסיים מיד בסוף משפט */
const VX_WORKLET=`class P extends AudioWorkletProcessor{constructor(){super();this.r=sampleRate/16000;this.p=0;this.s=0;this.n=0;this.b=new Int16Array(1600);this.i=0}
process(I){const c=I[0]&&I[0][0];if(!c)return true;for(let k=0;k<c.length;k++){this.s+=c[k];this.n++;this.p++;if(this.p>=this.r){this.p-=this.r;const v=Math.max(-1,Math.min(1,this.s/this.n));this.s=0;this.n=0;
this.b[this.i++]=v<0?v*32768:v*32767;if(this.i===1600){this.port.postMessage(this.b.slice(0).buffer);this.i=0}}}return true}}registerProcessor('vx-pcm',P)`;
function vxListen(opts){
  opts=opts||{};
  let ws=null, stream=null, src=null, node=null, mute=null, timer=null, limit=null, queue=[], fin='', tmp='', last=0, t0=0, over=false, closing=false, tail=false, res, rej;
  const done=new Promise((a,b)=>{ res=a; rej=b; });
  const text=()=>(fin+tmp).replace(/\s+/g,' ').trim();
  const mic=()=>{ if(stream) stream.getTracks().forEach(t=>t.stop()); [src,node,mute].forEach(n=>{ try{ n&&n.disconnect(); }catch(e){} }); stream=src=node=mute=null; };
  const finish=(err)=>{ if(over) return; over=true; clearInterval(timer); clearTimeout(limit); mic(); try{ ws&&ws.close(); }catch(e){}
    if(err&&!text()) rej(err); else res(text()); };
  const stop=()=>{ if(over||closing) return done; closing=true; limit=setTimeout(()=>finish(),9000);
    setTimeout(()=>{ if(over) return; const had=queue.length||ws; mic(); tail=true;      // זנב קצר, שהמילה האחרונה לא תיחתך
      if(ws&&ws._ok) ws.send(''); else if(!had) finish(); },300); return done; };
  const cancel=()=>{ if(over) return; fin=tmp=''; finish(); };
  (async()=>{
    try{
      if(!(navigator.mediaDevices&&navigator.mediaDevices.getUserMedia&&window.AudioWorkletNode)) throw new Error('הדפדפן הזה לא תומך בהקלטה');
      vxUnlock(); vxRoute('play-and-record');
      const sess=api(VX_BASE+'session',{method:'POST'},20000); sess.catch(()=>{});
      try{ stream=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,echoCancellation:true,noiseSuppression:true,autoGainControl:true}}); }
      catch(e){ throw new Error(e&&e.name==='NotAllowedError'?'אין הרשאה למיקרופון — אשר אותה בהגדרות הדפדפן':'המיקרופון לא זמין'); }
      if(over||closing){ mic(); finish(); return; }
      const c=VX.ctx; if(c.state!=='running') await c.resume();
      if(!c._vx){ const u=URL.createObjectURL(new Blob([VX_WORKLET],{type:'text/javascript'})); await c.audioWorklet.addModule(u); URL.revokeObjectURL(u); c._vx=true; }
      if(over||closing){ mic(); finish(); return; }
      src=c.createMediaStreamSource(stream); node=new AudioWorkletNode(c,'vx-pcm'); mute=c.createGain(); mute.gain.value=0;
      node.port.onmessage=e=>{ if(over||tail) return; if(ws&&ws.readyState===1&&ws._ok) ws.send(e.data); else if(queue.length<300) queue.push(e.data); };
      src.connect(node); node.connect(mute); mute.connect(c.destination);
      t0=last=Date.now(); if(opts.onStart) opts.onStart();
      const s=await sess; if(over) return;
      ws=new WebSocket(s.url,['soniox-api-key',s.key]);
      ws.onopen=()=>{ ws.send(JSON.stringify(s.config)); queue.forEach(b=>ws.send(b)); queue=[]; ws._ok=true; if(tail) ws.send(''); };
      ws.onmessage=e=>{ let d; try{ d=JSON.parse(e.data); }catch(_){ return; }
        if(d.error_code||d.error_type){ finish(new Error('התמלול נקטע — נסה שוב')); return; }
        const before=text(); let ended=false; tmp='';
        for(const t of d.tokens||[]){ if(t.text==='<end>'||t.text==='<fin>'){ ended=true; continue; } if(t.is_final) fin+=t.text; else tmp+=t.text; }
        const now=text(); if(now!==before){ last=Date.now(); if(opts.onText&&!over) opts.onText(now); }
        if(d.finished){ finish(); return; }
        if(ended&&opts.quick&&now) stop(); };
      ws.onerror=()=>finish(new Error('אין חיבור לשירות התמלול'));
      ws.onclose=()=>finish(closing?null:new Error('החיבור לתמלול נסגר'));
      timer=setInterval(()=>{ const n=Date.now(); if(closing) return;
        if(text()? (opts.silence&&n-last>opts.silence) : (opts.noSpeech&&n-t0>opts.noSpeech)) stop();
        else if(n-t0>(s.max_sec-6)*1000){ if(opts.onLimit) opts.onLimit(); stop(); } },200);
    }catch(e){ finish(new Error(vxErr(e,'ההקלטה נכשלה'))); }
  })();
  return {stop, cancel, done};
}

/* ── בועה: הקראת טקסט / תמלול הודעה קולית ── */
function vxMsg(id){ return ((S.waThread||{}).messages||[]).find(m=>String(m.id)===String(id)); }
function vxIsAudio(m){ return (m.media||[]).some(x=>x.type==='audio'); }
function vxBtn(m){
  if(!VX.ready||!m.id) return '';
  if(vxIsAudio(m)) return VX.tr[m.id]?'':`<button class="vx-b" data-vx="${escW(String(m.id))}" onpointerdown="event.stopPropagation()" onclick="vxTranscribe(this)" title="תמלול ההקלטה לטקסט">${icoI('file',14)} תמלול</button>`;
  if(!(m.text||'').trim()) return '';
  const on=VX.playId===m.id;
  return `<button class="vx-b ${on?'on':''}" data-vx="${escW(String(m.id))}" onpointerdown="event.stopPropagation()" onclick="vxRead(this)" title="${on?'עצור':'הקראת ההודעה'}" aria-label="${on?'עצור הקראה':'הקראת ההודעה'}">${icoI(on?'stop':'volume',15)}</button>`;
}
function vxTrHTML(m){ const t=VX.ready&&m.id&&VX.tr[m.id]; return t?`<div class="vx-tr">${escW(t)}</div>`:''; }
function vxPaint(id){
  document.querySelectorAll('.vx-b[data-vx]').forEach(b=>{ if(b.dataset.vx===String(id)){ const m=vxMsg(id); if(m) b.outerHTML=vxBtn(m); } });
}
async function vxRead(b){
  const id=b.dataset.vx, m=vxMsg(id); if(!m) return;
  vxUnlock(); const was=VX.playId; vxStopSay();
  if(was!=null){ VX.playId=null; vxPaint(was); if(was===m.id) return; }
  VX.playId=m.id; vxPaint(m.id);
  try{ await vxSay(m.text); }catch(e){ toast(vxErr(e,'הפעולה נכשלה — נסה שוב'),false,3500); }
  if(VX.playId===m.id){ VX.playId=null; vxPaint(m.id); }
}
async function vxGetTr(id){
  if(VX.tr[id]) return VX.tr[id];
  const r=await api(VX_BASE+'transcribe?wamid='+encodeURIComponent(id),{method:'POST'},120000);
  return VX.tr[id]=(r.text||'').trim()||'(לא זוהה דיבור בהקלטה)';
}
async function vxTranscribe(b){
  const id=b.dataset.vx; b.disabled=true; b.textContent='מתמלל…';
  try{ await vxGetTr(id); const x=document.getElementById('waMsgs'); if(x) x._sig=''; waRefreshMsgsOnly(); }
  catch(e){ toast(vxErr(e,'התמלול נכשל'),false,3500); vxPaint(id); }
}

/* ── הכתבה לתיבת התשובה ── */
function vxMicHTML(){
  if(!VX.ready) return '';
  const on=!!VX.rec;
  return `<button class="btn-ghost wa-ico vx-mic ${on?'on':''}" id="vxMic" onclick="vxMic()" title="${on?'סיום הכתבה':'הכתבה בקול'}" aria-label="${on?'סיום הכתבה':'הכתבה בקול'}">${icoI(on?'stop':'mic',18)}</button>`;
}
function vxMicPaint(){ const b=document.getElementById('vxMic'); if(b) b.outerHTML=vxMicHTML(); }
function vxMicStop(){ return VX.rec?VX.rec.stop().catch(()=>''):Promise.resolve(''); }
function vxRecording(){ return !!VX.rec; }
function vxLeave(){ if(VX.rec) VX.rec.cancel(); vxStopSay(); VX.playId=null; }   // מעבר שיחה: לא ממשיכים להקליט או להקריא
async function vxMic(){
  if(VX.rec){ vxMicStop(); return; }
  const ta=document.getElementById('waText'); if(!ta) return;
  vxUnlock(); vxStopSay(); if(VX.playId!=null){ const w=VX.playId; VX.playId=null; vxPaint(w); }
  const phone=S.waPhone, base=ta.value.trimEnd(); let shown=ta.value;
  const put=t=>{ const el=document.getElementById('waText'); if(!el||!t) return;
    if(S.waPhone!==phone||el.value!==shown){ if(VX.rec) VX.rec.cancel(); return; }   // עברו שיחה או התחילו להקליד — לא דורסים
    el.value=(base?base+' ':'')+t; el.style.height='auto'; el.style.height=Math.min(130,el.scrollHeight)+'px'; el.scrollTop=el.scrollHeight; shown=el.value; };
  const rec=VX.rec=vxListen({onText:put, noSpeech:15000, silence:30000, onStart:()=>vxBeep(880,120),
    onLimit:()=>toast('הגעת ל-3 דקות — לחץ שוב כדי להמשיך',true,3000)});
  vxMicPaint();
  try{ put(await rec.done); }catch(e){ toast(vxErr(e,'הפעולה נכשלה — נסה שוב'),false,3500); }
  if(VX.rec===rec) VX.rec=null;
  vxMicPaint();
}

/* ── 🚗 מצב נהיגה ── */
const VXD={on:false};
function vxTouch(){ return window.innerWidth<=760||window.matchMedia('(pointer:coarse)').matches; }
function vxDone(){ try{ return JSON.parse(localStorage.getItem('tr_vx_done')||'{}'); }catch(e){ return {}; } }
function vxMarkDone(phone,ts){
  const d=vxDone(), old=Date.now()/1000-90000; for(const k in d) if(d[k]<old) delete d[k];
  d[phone]=Math.max(d[phone]||0,ts||0); vxSetPref('done',JSON.stringify(d));
}
// מחכים לתשובה: ההודעה האחרונה מהלקוח או שביקש נציג (גם אם הבוט ענה אחריו), בתוך חלון 24 השעות, ולא דילגנו עליה. הישן קודם.
function vxWaiting(){
  const d=vxDone(), min=Date.now()/1000-23.8*3600;
  return (S.waConvs||[]).filter(c=>!c.archived&&(c.unread||c.awaiting_agent)&&c.ts>min&&c.ts>(d[c.phone]||0)).sort((a,b)=>a.ts-b.ts);
}
function vxStripHTML(){
  if(!VX.ready||!vxTouch()) return '';
  const n=vxWaiting().length;
  return `<button class="vx-strip" onclick="vxDriveOpen()">${icoI('car',18)}<b>מצב נהיגה</b><span>${n?n+' ממתינות לתשובה':'אין ממתינות'}</span></button>`;
}
const VX_CMD={
  send:'שלח|תשלח|לשלוח|שלחי|כן שלח|כן תשלח|כן לשלוח|אפשר לשלוח',
  redo:'מחדש|לא|תקן|לתקן|מהתחלה|מההתחלה|מחק|תמחק|בטל|לא לשלוח|לא תשלח|אל תשלח|לא אל תשלח',
  add:'תוסיף|הוסף|להוסיף|תוסיפי|המשך|להמשיך',
  skip:'דלג|תדלג|לדלג|הבא|הבאה|תעבור הלאה|אחר כך',
  again:'שוב|עוד פעם|תחזור|תקריא שוב|תקרא שוב|מה הוא אמר|מה היא אמרה',
  stop:'עצור|תעצור|סיום|סיים|לסיים|צא|יציאה'};
// רק אמירה שכולה פקודה, ו"כן" לבד לא שולח (נוסע ברכב, רדיו). "כן, תשלח לי כתובת" הוא תוכן ולא אישור שליחה.
function vxCmd(t,allowed){
  const s=String(t||'').toLowerCase().replace(/[^\p{L}\p{N}\s]/gu,' ').replace(/\s+/g,' ').trim();
  return (allowed||Object.keys(VX_CMD)).find(k=>VX_CMD[k].split('|').includes(s))||'';
}
function vxAgo(ts){
  const m=Math.max(0,Math.round((Date.now()/1000-ts)/60));
  if(m<2) return 'עכשיו'; if(m<60) return `לפני ${m} דקות`;
  const h=Math.round(m/60); return h===1?'לפני שעה':h===2?'לפני שעתיים':`לפני ${h} שעות`;
}
function vxDriveOpen(){
  vxDriveClose();
  const el=document.createElement('div'); el.id='vxDrive'; el.setAttribute('role','dialog'); el.setAttribute('aria-label','מצב נהיגה');
  document.body.appendChild(el); document.body.style.overflow='hidden';
  const vs=(VX.voices.length?VX.voices:[{id:VX.def}]), cur=vxPref('voice',VX.def), sp=vxPref('speed','1');
  el.innerHTML=`<div class="vxd-top"><b>${icoI('car',22)} מצב נהיגה</b><button class="vxd-x" onclick="vxDriveClose()" aria-label="סגירה">✕</button></div>
    <div class="vxd-intro">
      <p>המערכת מקריאה כל הודעה שמחכה לתשובה. אתה עונה בקול, שומע את התשובה, ורק אחרי שתגיד <b>"שלח"</b> היא נשלחת.</p>
      <p class="vxd-cmds">אפשר לומר בכל שלב: <b>דלג</b> · <b>שוב</b> · <b>עצור</b><br>אחרי שהתשובה הוקראה: <b>שלח</b> · <b>מחדש</b> · <b>תוסיף</b></p>
      <div class="vxd-set"><label>קול<select onchange="vxSetPref('voice',this.value)">${vs.map(v=>`<option value="${escW(v.id)}" ${v.id===cur?'selected':''}>${escW(v.id)}${v.gender?(v.gender==='female'?' (אישה)':v.gender==='male'?' (גבר)':''):''}</option>`).join('')}</select></label>
        <label>מהירות<select onchange="vxSetPref('speed',this.value)">${[['0.85','איטי'],['1','רגיל'],['1.15','מהיר'],['1.3','מהיר מאוד']].map(x=>`<option value="${x[0]}" ${x[0]===sp?'selected':''}>${x[1]}</option>`).join('')}</select></label>
        <button class="vxd-try" onclick="vxTry(this)">${icoI('volume',18)} דוגמה</button></div>
      <p class="vxd-note">להתחיל לפני הנסיעה, כשהטלפון במתקן. המסך צריך להישאר פתוח על המערכת.</p>
    </div>
    <button class="vxd-go" onclick="vxDriveStart()">${vxWaiting().length?`התחל · ${vxWaiting().length} ממתינות`:'התחל'}</button>`;
}
async function vxTry(b){ vxUnlock(); vxStopSay(); b.disabled=true;
  try{ await vxSay('היי נדב, יש Samsung Galaxy S26 Ultra בלבן, במלאי. המחיר 3,699 ₪. לשריין לך?'); }catch(e){ toast(vxErr(e,'הפעולה נכשלה — נסה שוב'),false,3500); }
  b.disabled=false; }
function vxDriveClose(){
  VXD.on=false; vxAct('stop'); vxStopSay(); if(VXD.ear) VXD.ear.cancel();
  if(VXD.lock){ VXD.lock.release().catch(()=>{}); VXD.lock=null; }
  const el=document.getElementById('vxDrive'); if(el){ el.remove(); document.body.style.overflow=''; if(S.view==='admin'&&S.adminTab==='wa') renderWa(); }
}
async function vxLock(){ try{ if(navigator.wakeLock&&VXD.on&&document.visibilityState==='visible') VXD.lock=await navigator.wakeLock.request('screen'); }catch(e){} }
document.addEventListener('visibilitychange',()=>{ if(!VXD.on) return; if(document.visibilityState==='visible') vxLock(); else vxAct('pause'); });

// כפתור או מעבר מסך: רושם פעולה וקוטע את מה שקורה עכשיו (הקראה / הקשבה / המתנה)
function vxAct(a){ VXD.act=a; VX._sayTk=null; vxHush(); if(VXD.ear) VXD.ear.cancel(); if(VXD.wake){ const w=VXD.wake; VXD.wake=null; w(); } }
function vxTake(){ const a=VXD.act; VXD.act=''; return a||''; }
function vxWait(ms){ return new Promise(r=>{ const t=ms?setTimeout(()=>{ VXD.wake=null; r(); },ms):0; VXD.wake=()=>{ clearTimeout(t); r(); }; }); }
async function vxdSay(t){ if(!VXD.act) await vxSay(t); }
async function vxdHear(opts){
  if(VXD.act) return '';
  const ear=VXD.ear=vxListen({...opts,onStart:()=>{ vxBeep(880,140); VXD.live=true; vxDraw(); },onText:t=>{ VXD.hearing=t; vxDraw(); }});
  VXD.live=false; VXD.hearing=''; vxDraw();
  try{ return await ear.done; } finally{ VXD.ear=null; VXD.live=false; VXD.hearing=''; }
}
function vxDraw(){
  const el=document.getElementById('vxDrive'); if(!el||!VXD.on) return;
  const c=VXD.conv, p=VXD.phase, btn=(a,t,cls)=>`<button class="${cls||''}" onclick="vxAct('${a}')">${t}</button>`;
  const status={load:'טוען…',read:'מקריא',ask:VXD.live?'מקשיב — דבר עכשיו':'פותח מיקרופון…',confirm:'כך זה יישלח',
    answer:VXD.live?'לשלוח? מקשיב…':'פותח מיקרופון…',sending:'שולח…',idle:'מחכה להודעות חדשות',paused:'מושהה'}[p]||'';
  let bt='';
  if(p==='confirm'||p==='answer') bt=btn('send','שלח','big ok')+btn('redo','מחדש')+btn('add','תוסיף')+btn('skip','דלג');
  else if(p==='ask') bt=`<button class="big rec" onclick="VXD.ear&&VXD.ear.stop()">${icoI('stop',26)} סיימתי</button>`+btn('again','שוב')+btn('skip','דלג');
  else if(p==='read') bt=btn('answer',icoI('mic',26)+' לענות','big')+btn('again','שוב')+btn('skip','דלג');
  else if(p==='paused') bt=btn('resume',icoI('mic',26)+' להמשיך','big')+(c?btn('again','שוב')+btn('skip','דלג'):'');
  const said=p==='ask'||p==='answer'?VXD.hearing:'';
  // הכפתורים נבנים מחדש רק כשהם באמת משתנים — אחרת לחיצה שנופלת על ציור מחדש (כל מילה שמתומללת) הולכת לאיבוד
  if(!el._run){ el._run=1; el.innerHTML=`<div class="vxd-top"><b></b><button class="vxd-x" onclick="vxDriveClose()" aria-label="סיום">סיום</button></div><div class="vxd-mid"></div><div class="vxd-bt"></div>`; }
  el.querySelector('.vxd-top b').innerHTML=`${icoI('car',22)} ${vxWaiting().length} ממתינות`;
  if(el._bt!==bt){ el._bt=bt; el.querySelector('.vxd-bt').innerHTML=bt; }
  el.querySelector('.vxd-mid').innerHTML=`<div class="vxd-st ${VXD.live?'live':''}">${status}</div>
      ${c?`<div class="vxd-nm">${escW(c.name||('+'+c.phone))}</div><div class="vxd-msg">${escW(VXD.shown||'')}</div>`:''}
      ${VXD.reply||(said&&p==='ask')?`<div class="vxd-rep"><small>התשובה שלך</small>${escW([VXD.reply,p==='ask'?said:''].filter(Boolean).join(' '))}</div>`:''}
      ${VXD.err?`<div class="vxd-err">${escW(VXD.err)}</div>`:''}`;
}
function vxPhase(p){ VXD.phase=p; vxDraw(); }
async function vxDriveStart(){
  vxUnlock(); Object.assign(VXD,{on:true,act:'',conv:null,reply:'',shown:'',err:'',phase:'load',told:false}); vxLock(); vxDraw();
  const run=VXD.run={};
  while(VXD.on&&VXD.run===run){
    try{ const c=vxWaiting()[0]; if(c){ VXD.told=false; await vxConv(c,run); } else await vxIdle(); }
    catch(e){ if(VXD.on&&VXD.run===run){ await vxFail(e); if(vxTake()==='skip'&&VXD.conv) vxMarkDone(VXD.conv.phone,VXD.conv.ts); } }
  }
}
// רשת / מיקרופון / ספק: אומרים מה קרה, עוצרים ומחכים ללחיצה — לא מנסים שוב בלופ
async function vxFail(e){
  VXD.err=vxErr(e,'משהו השתבש, אולי הקליטה חלשה'); VXD.act=''; vxPhase('paused');
  try{ await vxdSay(VXD.err+'. לחץ על הכפתור הגדול כדי להמשיך.'); }catch(_){}
  if(!VXD.act) await vxPause();
  VXD.err='';
}
async function vxPause(){
  if(!VXD.on) return; vxBeep(330,350); vxPhase('paused');
  do{ VXD.act=''; await vxWait(0); }while(VXD.on&&VXD.act==='pause');
  if(VXD.act==='resume') VXD.act='';
}
async function vxRefresh(){ const d=await api('/api/admin/wa/conversations?archived=0'); S.waConvs=d.conversations||[]; updateWaBadge(S.waConvs); }
async function vxIdle(){
  VXD.conv=null; VXD.reply=''; vxPhase('idle');
  if(!VXD.told){ VXD.told=true; await vxdSay('אין הודעות שמחכות לתשובה. כשתגיע הודעה חדשה, אקריא אותה.'); }
  if(!VXD.act) await vxWait(12000);
  const a=vxTake(); if(a==='pause'){ await vxPause(); vxTake(); }
  if(VXD.on){ try{ await vxRefresh(); }catch(e){} }   // נפילת רשת רגעית בזמן המתנה — מנסים שוב בסבב הבא
}
async function vxConv(c,run){
  const live=()=>VXD.on&&VXD.run===run;
  Object.assign(VXD,{conv:c,reply:'',shown:'',act:''}); vxPhase('load');
  const th=await api('/api/admin/wa/thread/'+encodeURIComponent(c.phone)), all=(th.messages||[]).filter(m=>m.text||(m.media||[]).length);
  if(!live()) return;
  const botLast=c.awaiting_agent&&all.length&&all[all.length-1].direction!=='in';
  let i=all.length; while(i>0&&(all[i-1].direction==='in'||(botLast&&(all[i-1].by_kind==='bot'||all[i-1].by_kind==='system')))) i--;
  const ms=all.slice(i).filter(m=>m.direction==='in').slice(-6);
  if(!ms.length||(th.window&&!th.window.in_window)){ vxMarkDone(c.phone,c.ts); return; }      // כבר ענו לו ממקום אחר, או שהחלון נסגר
  let lastTs=Math.max(c.ts||0,...ms.map(m=>m.ts||0)), close=()=>vxMarkDone(c.phone,lastTs);
  const line=m=>vxIsAudio(m)?(VX.tr[m.id]||'🎤 הודעה קולית'):(m.text||'').replace(/^\s*\[(image|video|document|file|sticker)[^\]]*\]\s*/,'')
    ||({image:'📷 תמונה',video:'🎬 סרטון',sticker:'מדבקה'}[((m.media||[])[0]||{}).type]||'📎 קובץ');
  VXD.shown=ms.map(line).join('\n');

  const read=async(list,intro)=>{
    vxPhase('read');
    let buf=intro;
    for(const m of list){
      if(VXD.act) return;
      if(vxIsAudio(m)){
        await vxdSay(buf+'הודעה קולית:'); buf=''; if(VXD.act) return;
        try{ await vxPlay(m.media.find(x=>x.type==='audio').url); }
        catch(e){ await vxdSay(await vxGetTr(m.id)); }      // הדפדפן לא מנגן את הפורמט → מקריאים תמלול
      } else buf+=({'📷 תמונה':'נשלחה תמונה','🎬 סרטון':'נשלח סרטון','מדבקה':'נשלחה מדבקה','📎 קובץ':'נשלח קובץ'}[line(m)]||line(m))+'\n';
    }
    if(buf) await vxdSay(buf);
  };
  const who=c.name&&!/^\+?\d+$/.test(c.name)?c.name:'לקוח בלי שם';
  let step='read', add=false, misses=0;
  while(live()) try{
    const a=vxTake();
    if(a==='pause'){ await vxPause(); continue; }
    if(a==='stop'){ vxDriveClose(); return; }
    if(a==='skip'){ close(); return; }
    if(a==='again'){ if(step!=='confirm') step='read'; }
    else if(a==='redo'){ VXD.reply=''; add=false; step='ask'; }
    else if(a==='add'){ add=true; step='ask'; }
    else if(a==='answer') step='ask';
    else if(a==='send'&&VXD.reply) step='send';

    if(step==='read'){
      await read(ms,`הודעה מ${who}, ${vxAgo(Math.max(...ms.map(m=>m.ts||0)))}.\n`);
      if(!VXD.act){ await vxdSay('מה לענות?'); if(!VXD.act) step='ask'; }
    }
    else if(step==='ask'){
      vxPhase('ask'); const t=await vxdHear({silence:2600,noSpeech:9000}); if(VXD.act) continue;
      if(!t){ if(++misses>1){ misses=0; await vxPause(); } else await vxdSay('לא שמעתי. מה לענות?'); continue; }
      misses=0; const k=vxCmd(t,['skip','again','stop']); if(k){ VXD.act=k; continue; }
      VXD.reply=add&&VXD.reply?VXD.reply+' '+t:t; add=false; step='confirm';
    }
    else if(step==='confirm'){
      vxPhase('confirm'); await vxdSay(VXD.reply+'\nלשלוח?'); if(VXD.act) continue;
      vxPhase('answer'); const t=await vxdHear({quick:true,silence:1300,noSpeech:8000}); if(VXD.act) continue;
      const k=vxCmd(t); if(k){ misses=0; VXD.act=k; continue; }
      if(++misses>2){ misses=0; await vxPause(); } else await vxdSay('לא הבנתי. אפשר לומר: שלח, מחדש, תוסיף, או דלג.');
    }
    else if(step==='send'){
      vxPhase('sending'); step='confirm';                          // כל תקלה מכאן חוזרת לאישור, והתשובה נשמרת
      const now=await api('/api/admin/wa/thread/'+encodeURIComponent(c.phone)); if(!live()) return;
      const more=(now.messages||[]).filter(m=>m.direction==='in'&&(m.ts||0)>lastTs&&(m.text||(m.media||[]).length));
      if(more.length){                                             // הלקוח הוסיף משהו בזמן שענינו — שומעים לפני ששולחים
        ms.push(...more); lastTs=Math.max(...more.map(m=>m.ts)); VXD.shown=ms.slice(-6).map(line).join('\n');
        await read(more,'רגע, הגיעה הודעה נוספת.\n'); continue;
      }
      let r;
      try{ r=await api('/api/admin/wa/send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({phone:c.phone,text:VXD.reply})},45000); }
      catch(e){ close(); await vxFail(new Error('לא ברור אם ההודעה ל'+who+' נשלחה. כדאי לבדוק בשיחה'+(e.detail?' ('+e.detail+')':''))); vxTake(); return; }   // לא שולחים שוב לבד — עלול לצאת כפול
      close();
      if(!(r&&r.sent)){ await vxdSay('ההודעה לא נשלחה, כי עברו 24 שעות מההודעה האחרונה של הלקוח. עוברים הלאה.'); return; }
      c.unread=c.awaiting_agent=false; vxBeep(1175,180); await vxdSay('נשלח.'); if(VXD.act!=='stop') vxTake(); return;
    }
  }catch(e){ if(live()) await vxFail(e); }
}
