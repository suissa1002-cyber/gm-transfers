/* 🎙️ קול בוואטסאפ (28/12/2026, אסי: "אנחנו הרבה בנהיגה") — הקראה, הכתבה ומצב נהיגה.
   נטען אחרי הסקריפט הראשי של index.html ומשתמש בעוזרים שלו (S, api, authH, fetchT, escW, icoI, toast).
   הכול חינם ובלי ספק חיצוני: קול Daniel (BlueV3) והתמלול (ivrit.ai) רצים על מחשבים שלנו (agents/voice_stt),
   דרך תור בשרת. הקול לא זמין → הקול המובנה של המכשיר (רובוטי) כגיבוי. ל-Claude אין API קולי.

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

const VX={ready:false, tr:{}, playId:null, rec:null, au:null, ctx:null};
const VX_BASE='/api/admin/wa/voice/';
const vxPref=(k,d)=>{ try{ return localStorage.getItem('tr_vx_'+k)||d; }catch(e){ return d; } };
const vxSetPref=(k,v)=>{ try{ localStorage.setItem('tr_vx_'+k,v); }catch(e){} };

async function vxInit(){
  if(VX._init) return; VX._init=true;
  try{ const r=await api(VX_BASE+'config'); VX.ready=!!r.ready; }
  catch(e){ VX._init=false; return; }
  if(window.speechSynthesis) speechSynthesis.getVoices();      // הרשימה נטענת ברקע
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
  if(!VX.spoke&&window.speechSynthesis){ VX.spoke=true; const u=new SpeechSynthesisUtterance(' '); u.volume=0; speechSynthesis.speak(u); }
  if(!VX.ctx){ const C=window.AudioContext||window.webkitAudioContext; if(C) VX.ctx=new C(); }
  if(VX.ctx&&VX.ctx.state!=='running') VX.ctx.resume().catch(()=>{});
}
function vxRoute(t){ try{ if(navigator.audioSession) navigator.audioSession.type=t; }catch(e){} }
function vxHush(){ if(VX.au) VX.au.pause(); if(window.speechSynthesis&&(speechSynthesis.speaking||speechSynthesis.pending)) speechSynthesis.cancel(); if(VX._endPlay) VX._endPlay(false); }   // end() עצמו מאפס את _endPlay — לא לאפס לפניו, ההבטחה לא תיסגר
// true = נוגן עד הסוף · false = נעצר באמצע · זורק = לא ניתן לנגן
function vxPlay(url,rate){
  vxHush(); vxRoute('playback');
  return new Promise((ok,no)=>{
    const a=VX.au, end=v=>{ if(VX._endPlay!==end) return; VX._endPlay=null; a.onended=a.onerror=null; ok(v); };
    VX._endPlay=end;
    const bad=()=>{ if(VX._endPlay!==end) return; VX._endPlay=null; a.onended=a.onerror=null; no(new Error('ההקלטה לא מתנגנת בדפדפן הזה')); };
    a.onended=()=>end(true); a.onerror=bad; a.src=url; a.defaultPlaybackRate=a.playbackRate=rate||1; a.play().catch(bad);
  });
}
// טקסט → משהו שנשמע טבעי בקול
function vxSpeakable(text){
  const num='(\\d{1,3}(?:,\\d{3})+|\\d+)(?:\\.(\\d{1,2}))?', nis='(?:₪|ש"ח|ש״ח|שח(?![\\u05d0-\\u05ea]))';
  const sh=(_,w,c)=>{ c=Number((c||'').padEnd(2,'0')); return w.replace(/,/g,'')+' שקלים'+(c?` ו-${c} אגורות`:''); };
  let t=String(text||'').replace(/[\u200e\u200f\u202a-\u202e\u2066-\u2069]/g,'')
    .replace(/(?:https?:\/\/|www\.)\S+/gi,u=>/payplus/i.test(u)?' קישור לתשלום ':' קישור ')
    .replace(/\n?\[[^\[\]\n]*·[^\[\]\n]*\]\s*$/,'')                       // שורת הכפתורים בסוף תבנית
    .replace(/\[(?:image|video|audio|document|file|sticker)[^\]]*\]/g,' ')
    .replace(/[\u{1F000}-\u{1FAFF}\u2190-\u21FF\u2300-\u27BF\u2B00-\u2BFF\uFE0F\u200D\u20E3]+/gu,' ').replace(/[*_~`]+/g,'')
    .replace(new RegExp(nis+'\\s*'+num,'g'),sh).replace(new RegExp(num+'\\s*'+nis,'g'),sh)
    .replace(/(^|\s)מס['׳]\s*(?=#?\d)/g,'$1מספר ').replace(/#(?=\d)/g,'');
  t=t.split('\n').map(x=>x.replace(/\s+/g,' ').trim()).filter(Boolean).map(x=>x+(/[.,!?:;…]$/.test(x)?'':'.')).join(' ');
  if(t.length>1500) t=t.slice(0,1500).replace(/\s\S*$/,'')+'… ההודעה ארוכה, ההמשך על המסך.';
  return /[\p{L}\p{N}]/u.test(t)?t:'';
}
function vxLang(t){ const n=r=>(t.match(r)||[]).length; if(n(/[\u05d0-\u05ea]/g)) return 'he';   // שם מוצר באנגלית בתוך משפט עברי = עברית
  const c={ar:n(/[\u0621-\u064a]/g),ru:n(/[\u0400-\u04ff]/g),en:n(/[A-Za-z]/g)}, b=Object.keys(c).sort((x,y)=>c[y]-c[x])[0]; return c[b]?b:'he'; }
function vxVoices(l){ const re=l==='he'?/^(he|iw)\b/i:new RegExp('^'+l+'\\b','i');
  return (window.speechSynthesis?speechSynthesis.getVoices():[]).filter(v=>re.test(v.lang.replace('_','-')))
    .sort((a,b)=>/premium|enhanced|natural|google|משופר/i.test(b.name)-/premium|enhanced|natural|google|משופר/i.test(a.name)); }
function vxChunks(t,max){ max=max||180;   // Chrome קוטע הקראה ארוכה באמצע — משפטים, עד ~180 תווים
  const o=[]; for(const p of t.match(/[^.!?…]+(?:[.!?…]+(?=\s|$)|[.!?…]|$)+/g)||[t]) for(const w of p.trim().match(new RegExp(`.{1,${max}}(?:\\s|$)|.{1,${max}}`,'g'))||[]){
    if(o.length&&(o[o.length-1]+' '+w).length<max) o[o.length-1]+=' '+w.trim(); else o.push(w.trim()); }
  return o; }
function vxUtter(t){
  vxRoute('playback');
  return new Promise((ok,no)=>{
    const u=VX.utt=new SpeechSynthesisUtterance(t), l=vxLang(t), vs=vxVoices(l);   // VX.utt: בלי הפניה חיה onend הולך לאיבוד
    const v=vs[0]; if(v) u.voice=v; u.lang=v?v.lang:({he:'he-IL',ar:'ar-SA',ru:'ru-RU',en:'en-US'})[l];
    u.rate=Number(vxPref('speed','1'))||1;
    let on=false, t0=Date.now(), w;
    const end=x=>{ if(VX._endPlay!==end) return; VX._endPlay=null; clearInterval(w); u.onend=u.onerror=u.onstart=null; ok(x); };
    const bad=()=>{ if(VX._endPlay!==end) return; VX._endPlay=null; clearInterval(w); no(new Error(vs.length?'המכשיר לא הצליח להקריא':'אין קול עברי במכשיר הזה')); };
    VX._endPlay=end; u.onstart=()=>{ on=true; }; u.onend=()=>end(true); u.onerror=bad;
    // אייפון לפעמים לא מודיע שסיים — בודקים לבד
    w=setInterval(()=>{ const busy=speechSynthesis.speaking||speechSynthesis.pending; if(busy) on=on||speechSynthesis.speaking;
      if(!busy&&on&&Date.now()-t0>800) end(true); else if(!on&&Date.now()-t0>5000){ speechSynthesis.cancel(); bad(); } },400);
    speechSynthesis.speak(u);
  });
}
// משפט אחד בקול הטבעי → blob
async function vxNatural(t){
  const r=await fetchT(VX_BASE+'speak',{method:'POST',headers:authH({'Content-Type':'application/json'}),body:JSON.stringify({text:t})},45000);
  if(!r.ok) throw new Error('http '+r.status);
  return r.blob();
}
async function vxSay(text){
  const busy=window.speechSynthesis&&(speechSynthesis.speaking||speechSynthesis.pending); vxHush(); const tk=VX._sayTk={}, off=()=>VX._sayTk!==tk;
  const t=vxSpeakable(text); if(!t) return true;
  let rest=t;
  if(/he|en/.test(vxLang(t))&&Date.now()>(VX.noNat||0)){
    const cs=vxChunks(t,100), get=i=>{ const p=i<cs.length?vxNatural(cs[i]):null; if(p) p.catch(()=>{}); return p; };
    let next=get(0), i=0;
    for(;i<cs.length;i++){
      let b; try{ b=await next; }catch(e){ if(off()) return false; VX.noNat=Date.now()+60000; break; }   // לא זמין → ממשיכים מאותו משפט בקול המכשיר
      if(off()) return false;
      next=get(i+1);                                            // המשפט הבא נטען בזמן שהנוכחי מתנגן
      const u=URL.createObjectURL(b);
      try{ if(!await vxPlay(u,Number(vxPref('speed','1'))||1)) return false; } finally{ URL.revokeObjectURL(u); }
      if(off()) return false;
    }
    if(i>=cs.length) return true;
    rest=cs.slice(i).join(' ');
  }
  if(!window.speechSynthesis) throw new Error('ההקראה לא זמינה כרגע');
  if(busy) await new Promise(r=>setTimeout(r,80));              // speak מיד אחרי cancel נבלע
  for(const c of vxChunks(rest)){ if(off()) return false; if(!await vxUtter(c)) return false; }
  return !off();
}
function vxStopSay(){ VX._sayTk=null; vxHush(); }
function vxBeep(f,ms){
  const c=VX.ctx; if(!c||c.state!=='running') return;
  const o=c.createOscillator(), g=c.createGain(), t=c.currentTime; o.frequency.value=f||880; g.gain.setValueAtTime(.18,t);
  g.gain.exponentialRampToValueAtTime(.001,t+(ms||160)/1000); o.connect(g); g.connect(c.destination); o.start(); o.stop(t+(ms||160)/1000);
}

/* ── הקשבה ──
   מקליט, מזהה מתי הפסיקו לדבר, ושולח לתמלול. opts: silence: מ"ש שקט אחרי דיבור שמסיימים · noSpeech: מ"ש בלי דיבור שמוותרים · max · onStart · onBusy
   onLive(text): הטקסט עד עכשיו, תוך כדי דיבור. בסיום הכול מתומלל שוב במלואו, והטקסט הסופי הוא הקובע */
const VX_WORKLET=`class P extends AudioWorkletProcessor{constructor(){super();this.r=sampleRate/16000;this.p=0;this.s=0;this.n=0;this.b=new Int16Array(1600);this.i=0}
process(I){const c=I[0]&&I[0][0];if(!c)return true;for(let k=0;k<c.length;k++){this.s+=c[k];this.n++;this.p++;if(this.p>=this.r){this.p-=this.r;const v=Math.max(-1,Math.min(1,this.s/this.n));this.s=0;this.n=0;
this.b[this.i++]=v<0?v*32768:v*32767;if(this.i===1600){this.port.postMessage(this.b.slice(0).buffer);this.i=0}}}return true}}registerProcessor('vx-pcm',P)`;
function vxListen(opts){
  opts=opts||{};
  let stream=null, src=null, node=null, mute=null, timer=null, bufs=[], rms=[], last=0, t0=0, spoke=false, hot=0, over=false, closing=false, res, rej;
  // אינדקסים ב-bufs (כל אחד 100 מ"ש): from=תחילת מה שנכלל בסופי · seg=תחילת הקטע החי · segHot=תחילת הדיבור בו · hotAt=דיבור אחרון · sent/seen=סוף מה שנשלח/הוצג
  let from=0, seg=0, segHot=-1, hotAt=-1, sent=0, seen=0, com='', epoch=0, flying=false, retry=0;
  const live=async()=>{
    const e=epoch, a=Math.max(seg,segHot), b=bufs.length, quiet=b-hotAt>=5; flying=true; sent=b;
    try{
      const r=await fetchT(VX_BASE+'dictate?live=1',{method:'POST',headers:authH({'Content-Type':'application/octet-stream'}),body:new Blob(bufs.slice(a,b))},9000);
      if(!r.ok) throw 0;
      const t=((await r.json()).text||'').replace(/\s+/g,' ').trim();
      if(over||closing||e!==epoch) return;
      const all=(com+' '+t).trim(); if(t) seen=b;          // לא זוהה כלום → זה לא "הוצג", ונשאר לתמלול הסופי
      if((quiet&&b-a>=50)||b-a>=200){ com=all; seg=b; segHot=hotAt>=b?b:-1; }   // משפט שנגמר בשתיקה ננעל, כדי שהקטעים יישארו קצרים
      if(all) opts.onLive(all);
    }catch(x){ retry=Date.now()+1500; if(e===epoch) sent=Math.min(sent,Math.max(seen,seg)); }   // קליטה חלשה: בשקט, הסופי ממילא מתמלל הכול
    finally{ flying=false; }
  };
  // ערכו את הטקסט ביד באמצע: מה שכבר הוצג שייך לעורך, וממשיכים רק ממה שנאמר אחריו
  const cut=()=>{ epoch++; from=seg=sent=seen; com=''; segHot=hotAt>=seen?seen:-1; };
  const done=new Promise((a,b)=>{ res=a; rej=b; });
  const mic=()=>{ if(stream) stream.getTracks().forEach(t=>t.stop()); [src,node,mute].forEach(n=>{ try{ n&&n.disconnect(); }catch(e){} }); stream=src=node=mute=null; };
  const finish=(err,text)=>{ if(over) return; over=true; clearInterval(timer); mic(); bufs=[]; if(err) rej(err); else res(text||''); };
  const cancel=()=>{ rec.cancelled=true; finish(); };
  const send=async()=>{
    rec.label=label(); if(opts.onBusy) opts.onBusy();
    const pcm=new Blob(bufs.slice(from)); mic();
    if(pcm.size<6400) return finish();                           // פחות מ-0.2 שנייה
    for(let i=0;;i++){                                           // קליטה נופלת בדרך → אותה הקלטה נשלחת שוב, לא מקליטים מחדש
      try{ const r=await api(VX_BASE+'dictate',{method:'POST',headers:{'Content-Type':'application/octet-stream'},body:pcm},70000); return finish(null,(r.text||'').replace(/\s+/g,' ').trim()); }
      catch(e){ if(over) return; if(e.status||i>=2) return finish(new Error(vxErr(e,'התמלול נכשל — אולי הקליטה חלשה'))); await new Promise(r=>setTimeout(r,1200)); }
    }
  };
  // זנב קצר אחרי העצירה, שהמילה האחרונה לא תיחתך
  const stop=()=>{ if(!over&&!closing){ closing=true; clearInterval(timer); setTimeout(()=>{ if(!over) send(); },250); } return done; };
  // מחשב נייד סגור: המיקרופון המובנה "עובד" אבל מחזיר אפסים גמורים. במחשב עוברים לבד למיקרופון אחר
  let alive=false, dead=0, swaps=0, swapping=false, told=false, picked='', raw=false; const tried=new Set();
  const label=()=>{ const t=stream&&stream.getAudioTracks()[0]; return (t&&t.label||'').replace(/^(Default|ברירת מחדל)\s*-\s*/i,'').replace(/\s*\((Built-in|Bluetooth)\)$/i,'').trim(); };
  const AU={channelCount:1,echoCancellation:true,noiseSuppression:true,autoGainControl:true}, RAW={channelCount:1,echoCancellation:false,noiseSuppression:false,autoGainControl:false};
  const open=async id=>{ const s=await navigator.mediaDevices.getUserMedia({audio:{...(raw?RAW:AU),...(id?{deviceId:{exact:id}}:{})}}); if(over){ s.getTracks().forEach(t=>t.stop()); return false; } stream=s; alive=false; dead=0; return true; };
  const wire=()=>{ const c=VX.ctx, nd=new AudioWorkletNode(c,'vx-pcm'); src=c.createMediaStreamSource(stream); node=nd; mute=c.createGain(); mute.gain.value=0;
    nd.port.onmessage=e=>{ if(node===nd) hear(e.data); }; src.connect(nd); nd.connect(mute); mute.connect(c.destination); };
  // בחירה ידנית באמצע הקלטה
  const quit=m=>{ const e=new Error(m); e.mic=true; rec.label=label(); finish(e); };
  const use=async(id,keep)=>{ swapping=true; picked=id; if(!keep) raw=vxPref('micraw','')===id;
    try{ const d=dead; mic(); if(await open(id)){ if(keep) dead=d; else if(opts.onConnect) opts.onConnect(label()); wire(); spoke=told=false; hot=0; t0=last=Date.now(); } }
    catch(e){ quit('המיקרופון שנבחר לא זמין כרגע'); }
    swapping=false; };
  const swap=async()=>{
    swapping=true; VX.micId=''; const was=label(), g=stream.getAudioTracks()[0].getSettings(); tried.add(g.groupId);
    try{
      for(const d of await navigator.mediaDevices.enumerateDevices()){
        if(over||closing) return;
        if(d.kind!=='audioinput'||/^(default|communications|)$/.test(d.deviceId)||d.deviceId===g.deviceId||tried.has(d.groupId)||tried.has(d.deviceId)) continue;
        tried.add(d.deviceId); mic();
        try{ if(!await open(d.deviceId)) return; wire(); swaps++; t0=last=Date.now(); swapping=false; return; }catch(e){}
      }
      finish(new Error(`המיקרופון${was?' "'+was+'"':''} לא קולט שום קול. אם המחשב הנייד סגור — פתח אותו, או חבר אוזניות עם מיקרופון`));
    }catch(e){ finish(new Error('המיקרופון לא קולט שום קול')); }
  };
  const hear=b=>{ if(over) return; bufs.push(b);
    const a=new Int16Array(b); let q=0;
    if(!alive){ if(a.some(x=>x)){ alive=true; if(picked){ t0=last=Date.now(); vxSetPref('micraw',raw?picked:''); if(opts.onStart) opts.onStart(); } else if(swaps){ VX.micId=stream.getAudioTracks()[0].getSettings().deviceId||''; toast('המיקרופון הקודם לא קלט — עברתי ל'+(label()||'מיקרופון אחר')+'. דבר עכשיו',true,4000); } } else dead++; } for(let i=0;i<a.length;i+=2) q+=a[i]*a[i]; const v=Math.sqrt(q/(a.length/2))/32768;
    rms.push(v); if(rms.length>25) rms.shift(); if(opts.onLevel) opts.onLevel(v);
    hot=v>Math.max(.006,Math.min(...rms)*2.4)?hot+1:0;           // ביחס לרעש הרקע של 2.5 השניות האחרונות (רכב)
    if(hot>=2){ if(!spoke&&opts.onSpeech) opts.onSpeech(); spoke=true; last=Date.now(); hotAt=bufs.length-1; if(segHot<0) segHot=Math.max(0,bufs.length-7); } };
  (async()=>{
    try{
      if(!(navigator.mediaDevices&&navigator.mediaDevices.getUserMedia&&window.AudioWorkletNode)) throw new Error('הדפדפן הזה לא תומך בהקלטה');
      vxUnlock(); vxRoute('play-and-record');
      api(VX_BASE+'warm',{method:'POST'},15000).then(r=>{ if(!r.stt) finish(new Error('התמלול לא זמין: מחשב התמלול לא מחובר כרגע')); }).catch(()=>{});
      const want=VX.micId||vxPref('mic',''); try{ if(want) try{ raw=vxPref('micraw','')===want; if(await open(want)) picked=want===VX.micId?'':want; }catch(e){ if(e&&e.name==='NotAllowedError') throw e; VX.micId=''; raw=false; } if(!stream&&!over) await open(); }      // micId = המיקרופון שעבד קודם בדף הזה
      catch(e){ throw new Error(e&&e.name==='NotAllowedError'?'אין הרשאה למיקרופון — אשר אותה בהגדרות הדפדפן':'המיקרופון לא זמין'); }
      if(over){ mic(); return; }
      const c=VX.ctx; if(c.state!=='running') await c.resume();
      if(!c._vx){ const u=URL.createObjectURL(new Blob([VX_WORKLET],{type:'text/javascript'})); await c.audioWorklet.addModule(u); URL.revokeObjectURL(u); c._vx=true; }
      if(over){ mic(); return; }
      if(!stream) return;                                        // עצרו עוד לפני שהמיקרופון נפתח
      wire(); t0=last=Date.now(); if(picked&&!vxTouch()){ if(opts.onConnect) opts.onConnect(label()); } else{ picked=''; if(opts.onStart) opts.onStart(); }
      timer=setInterval(()=>{ const n=Date.now(); if(swapping) return;
        if(picked&&!alive&&!closing){                             // מתחבר. 4 שניות בלי כלום → פותחים מחדש בלי עיבוד קול של הדפדפן; 12 שניות → מוותרים
          if(dead>=120) quit(`${label()||'המיקרופון'} לא התחבר`); else if(dead>=40&&!raw){ raw=true; use(picked,true); }
          return; }
        if(!alive&&!closing&&dead>=(swaps?40:20)&&!vxTouch()){ swap(); return; }                  // אייפון כמיקרופון / בלוטות' מתחברים כמה שניות
        if(opts.onQuiet&&!spoke&&!told&&n-t0>3000){ told=true; opts.onQuiet(); }
        if(spoke?(opts.silence&&n-last>opts.silence):(opts.noSpeech&&n-t0>opts.noSpeech)) stop();
        else if(n-t0>(opts.max||120000)){ if(opts.onLimit) opts.onLimit(); stop(); }
        if(opts.onLive&&!over&&!closing&&!flying&&segHot>=0&&n>retry&&bufs.length-sent>=6&&bufs.length-segHot>=10&&hotAt>=sent-5) live(); },100);
    }catch(e){ finish(new Error(vxErr(e,'ההקלטה נכשלה'))); }
  })();
  const rec={stop, cancel, done, cut, use, mic:()=>rec.label||label()}; return rec;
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
  const on=!!VX.rec, busy=on&&VX.busy, t=busy?'מתמלל…':on?'סיום הכתבה':'הכתבה בקול';
  return `<button class="btn-ghost wa-ico vx-mic ${busy?'busy':on?'on':''}" id="vxMic" onclick="vxMic()" title="${t}" aria-label="${t}">${busy?'':icoI(on?'stop':'mic',18)}</button>`;
}
function vxMicPaint(){ const b=document.getElementById('vxMic'); if(b) b.outerHTML=vxMicHTML(); }
function vxMicStop(){ return VX.rec?VX.rec.stop().then(()=>true,()=>false):Promise.resolve(true); }   // false = הסוף לא תומלל, לא לשלוח
function vxRecording(){ return !!VX.rec; }
function vxLeave(){ vxPickHide(); if(VX.rec) VX.rec.cancel(); vxStopSay(); VX.playId=null; }   // מעבר שיחה: לא ממשיכים להקליט או להקריא
/* בחירת מיקרופון (מחשב בלבד): קופצת כשלא שומעים כלום 3 שניות. הבחירה נשמרת בדפדפן הזה */
const vxMicName=l=>(l||'').replace(/^(Default|ברירת מחדל)\s*-\s*/i,'').replace(/\s*\((Built-in|Bluetooth)\)$/i,'').replace(/\s+/g,' ').trim();
function vxPickHide(){ const e=document.getElementById('vxPick'); if(e) e.remove(); }
async function vxPickShow(cur,dead){
  if(vxTouch()) return; let ds=[];
  try{ ds=(await navigator.mediaDevices.enumerateDevices()).filter(d=>d.kind==='audioinput'&&d.label&&!/^(default|communications|)$/.test(d.deviceId)); }catch(e){}
  const b=document.getElementById('vxMic'); vxPickHide(); if(!b||!ds.length) return;
  const el=document.createElement('div'), r=b.getBoundingClientRect(); el.id='vxPick'; el.setAttribute('role','dialog'); el.setAttribute('aria-label','בחירת מיקרופון');
  el.innerHTML=`<div class="vxk-h"><b>${dead?'המיקרופון לא התחבר':'לא שומע אותך'}</b><button onclick="vxPickHide()" aria-label="סגירה">✕</button></div><p>${ds.length>1?'באיזה מיקרופון להשתמש?':'זה המיקרופון היחיד שמחובר למחשב:'}</p>`+
    ds.map((d,i)=>{ const n=vxMicName(d.label), on=n===vxMicName(cur); return `<button class="vxk-r ${on?'on':''}" data-i="${i}">${icoI('mic',16)}<span class="vxk-n"><bdi>${escW(n)}</bdi>${/MacBook/i.test(n)?'<small>לא קולט כשהמחשב סגור</small>':/iPhone|iPad/i.test(n)?'<small>ליד המחשב, Wi-Fi ו-Bluetooth דלוקים</small>':''}</span>${on?'<i>בשימוש</i>':''}</button>`; }).join('');
  el.style.left=Math.max(8,Math.min(r.left,innerWidth-308))+'px'; el.style.bottom=(innerHeight-r.top+10)+'px'; document.body.appendChild(el);
  el.querySelectorAll('.vxk-r').forEach(x=>x.onclick=()=>{ const id=ds[+x.dataset.i].deviceId; vxSetPref('mic',id); VX.micId=''; vxPickHide(); if(VX.rec) VX.rec.use(id); else vxMic(); });
}
async function vxMic(){
  if(VX.rec){ vxMicStop(); return; }
  vxPickHide();
  const ta=document.getElementById('waText'); if(!ta) return;
  vxUnlock(); vxStopSay(); if(VX.playId!=null){ const w=VX.playId; VX.playId=null; vxPaint(w); }
  const phone=S.waPhone; VX.busy=false;
  let box=ta, base=ta.value.trimEnd(), shown=ta.value, any=false; const ph=ta.placeholder;
  const cur=()=>{ const el=document.getElementById('waText'); if(!el||S.waPhone!==phone) return null;
    if(el!==box){ box=el; if(!el.value) el.value=shown; }      // המסך צויר מחדש באמצע ההכתבה
    return el; };
  const mine=el=>{ if(el.value===shown) return; base=el.value.trimEnd(); shown=el.value; rec.cut(); };   // הקלידו או מחקו באמצע
  const put=(el,t)=>{ el.value=shown=(base+' '+t).trim(); el.style.height='auto'; el.style.height=Math.min(130,el.scrollHeight)+'px'; el.scrollTop=el.scrollHeight; };
  const rec=VX.rec=vxListen({noSpeech:15000, silence:10000,
    onLevel:v=>{ const b=document.getElementById('vxMic'); if(b) b.style.setProperty('--lv',Math.min(1,Math.sqrt(v/.12)).toFixed(2)); },
    onConnect:l=>{ const el=cur(); if(el) el.placeholder='מתחבר ל-'+(l||'מיקרופון')+'… חכה לצפצוף'; },
    onQuiet:()=>{ if(VX.rec===rec) vxPickShow(rec.mic()); }, onSpeech:vxPickHide,
    onStart:()=>{ vxBeep(880,120); const el=cur(); if(el) el.placeholder='מקשיב… דבר עכשיו'; },
    onLive:t=>{ const el=cur(); if(!el) return; if(el.value!==shown) return mine(el); any=true; put(el,t); },
    onBusy:()=>{ VX.busy=true; vxMicPaint(); const el=cur(); if(el){ mine(el); el.readOnly=true; } },
    onLimit:()=>toast('הגעת ל-2 דקות — לחץ שוב כדי להמשיך',true,3000)});
  vxMicPaint();
  try{
    const t=await rec.done, el=cur();
    if(t&&el) put(el,t);
    else if(!t&&!any&&VX.rec===rec&&!rec.cancelled) toast('לא נשמע דיבור'+(rec.mic()?' במיקרופון '+rec.mic():'')+' — נסה שוב',false,4000), vxPickShow(rec.mic());
  }catch(e){ toast(any?'הסוף אולי לא נקלט — בדוק את הטקסט לפני השליחה':vxErr(e,'ההקלטה נכשלה'),false,4500); if(e.mic&&VX.rec===rec) vxPickShow(rec.mic(),true); }
  box.readOnly=false; if(/^(מקשיב|מתחבר)/.test(box.placeholder)) box.placeholder=ph;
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
  api(VX_BASE+'warm',{method:'POST'},15000).catch(()=>{});   // המודל עולה לזיכרון עוד לפני התשובה הראשונה
  vxDriveClose();
  const el=document.createElement('div'); el.id='vxDrive'; el.setAttribute('role','dialog'); el.setAttribute('aria-label','מצב נהיגה');
  document.body.appendChild(el); document.body.style.overflow='hidden';
  const sp=vxPref('speed','1');
  el.innerHTML=`<div class="vxd-top"><b>${icoI('car',22)} מצב נהיגה</b><button class="vxd-x" onclick="vxDriveClose()" aria-label="סגירה">✕</button></div>
    <div class="vxd-intro">
      <p>המערכת מקריאה כל הודעה שמחכה לתשובה. אתה עונה בקול, שומע את התשובה, ורק אחרי שתגיד <b>"שלח"</b> היא נשלחת.</p>
      <p class="vxd-cmds">אפשר לומר בכל שלב: <b>דלג</b> · <b>שוב</b> · <b>עצור</b><br>אחרי שהתשובה הוקראה: <b>שלח</b> · <b>מחדש</b> · <b>תוסיף</b></p>
      <div class="vxd-set"><label>מהירות<select onchange="vxSetPref('speed',this.value)">${[['0.85','איטי'],['1','רגיל'],['1.15','מהיר'],['1.3','מהיר מאוד']].map(x=>`<option value="${x[0]}" ${x[0]===sp?'selected':''}>${x[1]}</option>`).join('')}</select></label>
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
  const ear=VXD.ear=vxListen({...opts,max:60000,onStart:()=>{ vxBeep(880,140); VXD.live=true; vxDraw(); },onBusy:()=>{ vxBeep(660,90); VXD.live=false; VXD.busy=true; vxDraw(); }});
  VXD.live=VXD.busy=false; VXD.hear=''; vxDraw();
  try{ return await ear.done; } finally{ VXD.ear=null; VXD.live=VXD.busy=false; }
}
function vxDraw(){
  const el=document.getElementById('vxDrive'); if(!el||!VXD.on) return;
  const c=VXD.conv, p=VXD.phase, rep=((VXD.reply||'')+' '+(p==='ask'&&VXD.hear||'')).trim(), btn=(a,t,cls)=>`<button class="${cls||''}" onclick="vxAct('${a}')">${t}</button>`;
  const status={load:'טוען…',read:'מקריא',ask:VXD.busy?'מתמלל…':VXD.live?'מקשיב — דבר עכשיו':'פותח מיקרופון…',confirm:'כך זה יישלח',
    answer:VXD.busy?'רגע…':VXD.live?'לשלוח? מקשיב…':'פותח מיקרופון…',sending:'שולח…',idle:'מחכה להודעות חדשות',paused:'מושהה'}[p]||'';
  let bt='';
  if(p==='confirm'||p==='answer') bt=btn('send','שלח','big ok')+btn('redo','מחדש')+btn('add','תוסיף')+btn('skip','דלג');
  else if(p==='ask') bt=`<button class="big rec" onclick="VXD.ear&&VXD.ear.stop()">${icoI('stop',26)} סיימתי</button>`+btn('again','שוב')+btn('skip','דלג');
  else if(p==='read') bt=btn('answer',icoI('mic',26)+' לענות','big')+btn('again','שוב')+btn('skip','דלג');
  else if(p==='paused') bt=btn('resume',icoI('mic',26)+' להמשיך','big')+(c?btn('again','שוב')+btn('skip','דלג'):'');
  // הכפתורים נבנים מחדש רק כשהם באמת משתנים — אחרת לחיצה שנופלת על ציור מחדש (מעבר בין שלבים) הולכת לאיבוד
  if(!el._run){ el._run=1; el.innerHTML=`<div class="vxd-top"><b></b><button class="vxd-x" onclick="vxDriveClose()" aria-label="סיום">סיום</button></div><div class="vxd-mid"></div><div class="vxd-bt"></div>`; }
  el.querySelector('.vxd-top b').innerHTML=`${icoI('car',22)} ${vxWaiting().length} ממתינות`;
  if(el._bt!==bt){ el._bt=bt; el.querySelector('.vxd-bt').innerHTML=bt; }
  el.querySelector('.vxd-mid').innerHTML=`<div class="vxd-st ${VXD.live?'live':''}">${status}</div>
      ${c?`<div class="vxd-nm">${escW(c.name||('+'+c.phone))}</div><div class="vxd-msg">${escW(VXD.shown||'')}</div>`:''}
      ${rep?`<div class="vxd-rep"><small>התשובה שלך</small>${escW(rep)}</div>`:''}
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
      vxPhase('ask'); const t=await vxdHear({silence:2000,noSpeech:9000,onLive:t=>{ VXD.hear=t; vxDraw(); }}); if(VXD.act) continue;
      if(!t){ if(++misses>1){ misses=0; await vxPause(); } else await vxdSay('לא שמעתי. מה לענות?'); continue; }
      misses=0; const k=vxCmd(t,['skip','again','stop']); if(k){ VXD.act=k; continue; }
      VXD.reply=add&&VXD.reply?VXD.reply+' '+t:t; add=false; step='confirm';
    }
    else if(step==='confirm'){
      vxPhase('confirm'); await vxdSay(VXD.reply+'\nלשלוח?'); if(VXD.act) continue;
      vxPhase('answer'); const t=await vxdHear({silence:900,noSpeech:8000}); if(VXD.act) continue;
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
