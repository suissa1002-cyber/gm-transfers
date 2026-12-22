/* ⚠️ נוצר אוטומטית ע"י agents/homepage/design/build_header_js.py — אין לערוך ידנית.
   מקור: gm_nav.GM_SEARCH_JS + gm_nav.GM_HEADER_JS.
   נטען בעמודים שמקבלים את ההדר המשותף מאופציית WP (מוצר/חוק/תודה), כי WordPress
   מסנן <script> משמירת אופציה — ולכן ההתנהגות לא יכולה לנסוע בתוך המרקאפ. */
(function () {
  if (window.__gmHeaderJS) return;
  window.__gmHeaderJS = true;

var _gsT=null,_gsSeq=0;   /* var: ההדר וגם עמודים ותיקים מכלילים את הבלוק — כפילות חייבת להיות חוקית */
function gmGoSearch(e,sfx){ e.preventDefault(); const v=document.getElementById('gsrch-'+sfx).value.trim();
  if(v) location.href='https://greenmobile.co.il/search/?q='+encodeURIComponent(v); return false; }
function gmSearchInput(inp,sfx){ const q=inp.value.trim(), box=document.getElementById('gsrch-sug-'+sfx);
  inp.closest('.gsrch').classList.toggle('has-text', inp.value.length>0);
  clearTimeout(_gsT); if(q.length<2){ box.classList.remove('show'); box.innerHTML=''; return; }
  _gsT=setTimeout(()=>gmRunSearch(q,box),180); }
function gmClearSearch(sfx){ const inp=document.getElementById('gsrch-'+sfx); inp.value='';
  inp.closest('.gsrch').classList.remove('has-text');
  const box=document.getElementById('gsrch-sug-'+sfx); box.classList.remove('show'); box.innerHTML=''; inp.focus(); }
var GM_FIBO='https://greenmobile.co.il/wp-content/plugins/ajax-search-for-woocommerce-premium/includes/Engines/TNTSearchMySQL/Endpoints/search.php';
function gmRunSearch(q,box){ const seq=++_gsSeq; box.innerHTML='<div class="sempty">מחפש…</div>'; box.classList.add('show');
  const u=GM_FIBO?GM_FIBO+'?s='+encodeURIComponent(q):'/api/mock/search?q='+encodeURIComponent(q)+'&limit=7';
  fetch(u).then(r=>r.json()).then(d=>{
    if(seq!==_gsSeq) return;
    let res=(d&&d.results)||[];
    if(GM_FIBO){ let prods=((d&&d.suggestions)||[]).filter(x=>x.type==='product');
      /* דיוק דגם: מספר בחיפוש (17, 512...) חייב להופיע בשם המוצר — המנוע משלים
         התאמות חלקיות (16 במקום 17); מסננים, עם נסיגה אם הרשימה מתרוקנת */
      const qn=(q.match(/\d+/g)||[]);
      if(qn.length){ const strict=prods.filter(x=>qn.every(n=>(x.value||'').includes(n)));
        if(strict.length) prods=strict; }
      res=prods.slice(0,7).map(x=>{ let im=x.image_src||x.thumb_url||'';
        if(!im&&x.thumb_html){ const m=x.thumb_html.match(/src="([^"]+)"/); if(m) im=m[1]; }
        return {name:x.value,url:x.url,img:im,priceHtml:x.price||''}; }); }
    if(!res.length){ box.innerHTML='<div class="sempty">לא נמצאו תוצאות</div>'; return; }
    const esc=s=>(s||'').replace(/</g,'&lt;').replace(/>/g,'&gt;');
    let h=res.map(p=>'<a href="'+p.url+'"><img src="'+(p.img||'')+'" alt="" loading="lazy"><span class="snm">'+esc(p.name)+'</span><span class="spr">'+(p.priceHtml!=null&&p.priceHtml!==''?p.priceHtml:(p.price!=null?'₪'+p.price.toLocaleString('en-US'):''))+'</span></a>').join('');
    h+='<a class="sall" href="https://greenmobile.co.il/search/?q='+encodeURIComponent(q)+'">כל התוצאות ל\u201c'+esc(q)+'\u201d</a>';
    box.innerHTML=h;
  }).catch(()=>{ if(seq===_gsSeq) box.innerHTML='<div class="sempty">שגיאת חיפוש</div>'; }); }
document.addEventListener('click',e=>{ if(!e.target.closest('.gsrch')) document.querySelectorAll('.gsrch-sug').forEach(b=>b.classList.remove('show')); });

  /* ייצוא לגלובל: הטפסים בהדר קוראים ל-gmGoSearch/gmSearchInput ב-onsubmit/oninput */
  window.gmGoSearch = gmGoSearch;
  window.gmSearchInput = gmSearchInput;
  window.gmClearSearch = gmClearSearch;
  window.gmRunSearch = gmRunSearch;
})();

/* ⚠️ Green Care לפי פריט בסל: ה-API ממפה למוצר-האב, ובסל הפריט הוא וריאציה
   (S25 FE 512GB=51289 → 34808). חיפוש לפי הוריאציה החזיר כלום → הכרטיסייה לא צוירה
   ושורת השירות מוסתרת → "נוסף" אבל לא רואים בסל (17/11). שאילתה פר-פריט, ממופה
   למזהה שביקשנו; conf.pid = האב (לשליחת הבחירה). */
/* שם-המכשיר כפי שהשרת שומר בשורת השירות (short_phone ב-gm-services.php: חיתוך
   במפריד הראשון " – "/", " וכו', עד 34 תווים). התאמה לפי slice(0,14) נכשלה בכותרות
   כמו "סמארטפון מהיר, חזק…" (הפסיק נחתך בשרת) → הכרטיסייה לא סומנה "נוסף" (17/11). */
window.gmGcShort=window.gmGcShort||function(n){
  /* חיתוך על הכותרת הגולמית (get_the_title מחזיר &#8211; כישות — בדיוק כמו בשרת), ורק אז פענוח */
  n=String(n||'');
  var seps=[' – ',' — ',' - ','، ',', '];
  for(var i=0;i<seps.length;i++){ var p=n.indexOf(seps[i]); if(p>-1){ n=n.slice(0,p); break; } }
  var t=document.createElement('textarea'); t.innerHTML=n; n=t.value.trim();
  if(n.length>34) n=n.slice(0,34);
  return n.toLowerCase();
};
window.gmGcFetch=window.gmGcFetch||function(ids){
  return Promise.all((ids||[]).map(function(id){
    return fetch('/wp-json/gm-services/v1/greencare?ids='+id,{credentials:'same-origin'})
      .then(function(r){return r.json();}).then(function(x){
        var it=(x&&x.items)||{}, k=Object.keys(it)[0];
        if(!k) return null; var c=it[k]; c.pid=k; return [String(id),c]; })
      .catch(function(){return null;});
  })).then(function(l){ var m={}; l.forEach(function(e){ if(e) m[e[0]]=e[1]; }); return m; });
};

/* ── Header boost (אסי 31/07): הדר דביק בכל האתר + פונט ניווט מודגש + לוגו.
   למה ב-JS: (1) header.site{position:sticky} קיים ב-CSS של כל עמוד, אבל
   html/body{overflow-x:hidden} (מהתבניות) מבטל sticky בשקט בכל הצאצאים —
   ו-overflow:clip אסור על html כי הוא חותך את מגירת התפריט (position:fixed,
   הלקח מ-31/07). position:fixed עובד גם תחת hidden ⇒ הצמדה ב-JS עם ממלא-מקום.
   (2) ה-CSS של ההדר אפוי בכל עמוד בנפרד — הזרקת <style> מאוחרת מיישרת את
   כולם ממקור אחד בלי לבנות מחדש עשרות עמודים. z-index 55 < 60 (overlay). */
(function () {
  if (window.__gmHdrBoost) return; window.__gmHdrBoost = 1;
  var st = document.createElement('style'); st.id = 'gm-hdr-boost';
  st.textContent = 'nav.cats{font-size:1.02rem;font-weight:700;}'
    + '.gmnav{font-size:1rem;font-weight:700;}'
    + '.logo-img{height:40px!important;}'
    + '@media (max-width:820px){.logo-img{height:32px!important;}}'
    + '.mnav-head .logo-img{height:26px!important;}'
    + 'header.site.gm-hfix{position:fixed;top:0;left:0;right:0;z-index:55;'
    + 'box-shadow:0 6px 24px rgba(10,12,15,.08);}';
  /* ⚠️ לסוף ה-body ולא ל-head: בעמודים האפויים (בית/קטלוג) ה-CSS יושב בתוך
     ה-body — style שמוזרק ל-head מפסיד לו בסדר המסמך. אחרון במסמך = מנצח. */
  (document.body || document.head).appendChild(st);
  function init() {
    var hdr = document.querySelector('header.site');
    if (!hdr || hdr.__gmHfix) return;
    hdr.__gmHfix = 1;
    var ph = document.createElement('div'); ph.style.display = 'none';
    hdr.parentNode.insertBefore(ph, hdr.nextSibling);
    var fixed = false;
    function upd() {
      var y = window.pageYOffset || document.documentElement.scrollTop || 0;
      if (y > 2 && !fixed) {
        ph.style.height = hdr.offsetHeight + 'px'; ph.style.display = 'block';
        hdr.classList.add('gm-hfix'); fixed = true;
      } else if (y <= 2 && fixed) {
        hdr.classList.remove('gm-hfix'); ph.style.display = 'none'; fixed = false;
      }
    }
    window.addEventListener('scroll', upd, { passive: true });
    window.addEventListener('resize', function () {
      if (fixed) { hdr.classList.remove('gm-hfix'); ph.style.display = 'none'; fixed = false; }
      upd();
    }, { passive: true });
    upd();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();

if (!window.toggleNav) { window.toggleNav = function () {
  var n = document.getElementById('mnav'), o = document.getElementById('mnavOverlay');
  var open = n.classList.toggle('open'); o.classList.toggle('open', open);
  document.body.style.overflow = open ? 'hidden' : '';
}; }

/* ── מקור אחד לקריאת הסל ──
   ⚠️ למה זה קיים (אסי, 11/08/2026): בטעינת עמוד הבית יצאו **שלוש** קריאות
   נפרדות ל-store/v1/cart — ההדר, המיני-סל והפס בעמוד המוצר — כל אחת 1.1 עד
   2.4 שניות. אותו מידע בדיוק, שלוש פעמים, כמעט 5 שניות מבוזבזות.

   כאן מאחדים: מי שמבקש בזמן שקריאה כבר באוויר מצטרף אליה, ומי שמבקש מיד
   אחריה מקבל את התשובה השמורה. ⛔ המטמון קצר בכוונה (1.5 שניות) — הוא נועד
   לאחד את הפרץ בטעינה, לא להחזיק מצב סל ישן. כל פעולה שמשנה את הסל קוראת
   ל-gmCartGet(true) ודורסת אותו, ולכן המונה לעולם לא מציג מצב שלפני ההוספה.

   ⛔ עותק זהה יושב ב-static/product/gm-product.js: שני הקבצים נטענים בסדר
   משתנה, והשומר הראשון מבטיח שמי שמגיע ראשון הוא זה שמגדיר. */
(function () {
  if (window.gmCartGet) return;
  var API = '/wp-json/wc/store/v1/cart', TTL = 1500;
  var orig = window.fetch.bind(window);
  var inflight = null, cached = null, at = 0;
  window.gmCartNonce = null;

  /* מחזיר Response. ⛔ תמיד משוכפל — קורא שקרא את הגוף שורף אותו לשאר. */
  function raw(force) {
    if (!force && cached && Date.now() - at < TTL) return Promise.resolve(cached.clone());
    if (!force && inflight) return inflight.then(function (r) { return r.clone(); });
    var p = orig(API, { credentials: 'same-origin' }).then(function (r) {
      cached = r.clone(); at = Date.now();
      if (inflight === p) inflight = null;
      window.gmCartNonce = r.headers.get('Nonce') || window.gmCartNonce;
      return r;
    }).catch(function (e) { if (inflight === p) inflight = null; throw e; });
    if (!force) inflight = p;
    return p.then(function (r) { return r.clone(); });
  }

  window.gmCartGet = function (force) { return raw(force).then(function (r) { return r.json(); }); };
  window.gmCartInvalidate = function () { cached = null; at = 0; };

  /* ⚠️ רוב עמודי האתר **אופים** עותק ישן של קוד הסל ב-HTML שלהם מזמן הבנייה,
     והעותק הזה מושך את הסל בעצמו — לכן איחוד ברמת המודולים לבדו לא מספיק
     (נמדד 11/08/2026: שתי קריאות חופפות, 1833ms ו-2721ms על אותו מידע).
     כאן מאחדים בשכבת הרשת: כל GET לסל מצטרף לקריאה שכבר באוויר, מי שהוא
     שיהיה. ⛔ POST לא נוגעים בו לעולם — הוספה/הסרה חייבות להגיע לשרת. */
  window.fetch = function (input, init) {
    try {
      if (window.gmCartDedupe !== false) {
        var url = typeof input === 'string' ? input : (input && input.url) || '';
        var m = ((init && init.method) || (input && input.method) || 'GET').toUpperCase();
        if (m === 'GET' && url.indexOf(API) !== -1 && url.indexOf(API + '/') === -1) {
          return raw(false);
        }
      }
    } catch (e) { /* כל תקלה כאן = מעבר שקוף ל-fetch המקורי */ }
    return orig.apply(null, arguments);
  };
})();

/* ── מיני-סל משותף: ספירה חיה + מגירה, זהה בכל עמוד. ──
   הבעיה שנפתרת: ספירת הסל נאפתה "0" לתוך עמוד המטמון של LiteSpeed —
   כאן מושכים את הסל האמיתי מ-Store API בכל טעינה ומעדכנים באדג'+פיל.
   בעמוד מוצר (.gm-atc קיים) ה-gm-product.js הייעודי הוא הבעלים — פה יוצאים. */
(function () {
  if (window.__gmHdrCart) return;
  if (document.querySelector('.gm-atc')) return;
  window.__gmHdrCart = true;
  var API = '/wp-json/wc/store/v1/cart', nonce = null;
  function esc(s){var d=document.createElement('div');d.textContent=(s==null?'':s);return d.innerHTML;}
  /* Store API מחזיר שמות מקודדי-ישויות (&#8211;) — מפענחים לפני esc, אחרת הישות מוצגת כטקסט */
  function dec(s){var t=document.createElement('textarea');t.innerHTML=(s==null?'':String(s));return t.value;}
  function money(c,m){return '‏₪'+(c/Math.pow(10,m||0)).toLocaleString('en-US');}
  function get(force){return window.gmCartGet(force).then(function(c){nonce=window.gmCartNonce;return c;});}
  function op(path,payload){
    var run = nonce ? Promise.resolve(nonce) : get().then(function(){return nonce;});
    return run.then(function(n){
      return fetch(API+'/'+path,{method:'POST',credentials:'same-origin',
        headers:{'Content-Type':'application/json','Nonce':n},body:JSON.stringify(payload)});
    }).then(function(r){nonce=r.headers.get('Nonce')||nonce;return r.json();});
  }
  function setCount(n){
    var mb=document.querySelector('.mcart-b'); if(mb) mb.textContent=n;
    var pill=document.querySelector('.cart-pill');
    if(pill){var svg=pill.querySelector('svg'); pill.innerHTML=(svg?svg.outerHTML:'')+' הסל שלי ('+n+')';}
    document.querySelectorAll('.cart-count-n').forEach(function(e){e.textContent=n;});
  }
  var SIDE_HTML='<div class="cart-side" id="cartSide">'+
    '<div class="side-h"><b>שווה להוסיף עכשיו 🚀</b>'+
    '<small>האביזרים שמתאימים למכשירים שבסל</small></div>'+
    '<div class="side-scroll" id="cartSideList"></div></div>';
  /* ⚠️ רוב עמודי האתר **אופים** את מגירת הסל ב-HTML שלהם (העתק של הקוד הזה
     מזמן הבנייה). לכן v2 לא יכול "לדלג אם קיים" — הוא משדרג את הקיים:
     עוטף את תוכנו ב-.cart-main ומוסיף את פס התוספות. ככה השדרוג חל בכל
     עמוד מיד, בלי לבנות מחדש עשרות עמודים. (אסי, 08/08) */
  function upgrade(d){
    if(!d || d.querySelector('.cart-main')) return;
    var main=document.createElement('div'); main.className='cart-main';
    while(d.firstChild) main.appendChild(d.firstChild);
    d.appendChild(main);
    d.insertAdjacentHTML('beforeend', SIDE_HTML);
    d.classList.add('no-rail');
  }
  function ensure(){
    var ex=document.getElementById('cartDrawer');
    if(ex){ upgrade(ex); return; }
    var w=document.createElement('div');
    w.innerHTML=''+
      '<div class="cart-overlay" id="cartOverlay"></div>'+
      '<aside class="cart-drawer no-rail gmv2" id="cartDrawer" aria-label="עגלת הקניות">'+
      '<div class="cart-main">'+
      '<div class="cart-head"><strong>הסל שלי (<span class="cart-count-n">0</span>)</strong>'+
      '<button class="mclose" id="cartClose" aria-label="סגור">×</button></div>'+
      '<div class="cart-ship" id="cartShip"></div>'+
      '<div class="cart-items" id="cartItems"></div>'+
      '<div class="cart-foot"><div class="cart-subtotal"><span>סכום ביניים</span><span class="cs-amt" id="cartSubtotal">‏₪0</span></div>'+
      '<div class="cart-note">המשלוח מחושב בעמוד התשלום</div>'+
      gmBpCartHtml()+
      '<a class="cart-checkout" href="/מעבר-לתשלום/">מעבר לתשלום</a></div></div>'+
      SIDE_HTML+'</aside>';
    while(w.firstChild) document.body.appendChild(w.firstChild);
    document.getElementById('cartOverlay').addEventListener('click',close);
    document.getElementById('cartClose').addEventListener('click',close);
  }
  /* ── שורת "תשלום חודשי" של Blender בתחתית המגירה ──
     מבוססת על סכום הסל (לא על מחיר מוצר). הנתונים מגיעים מ-window.gmBpCfg
     שמוזרק ב-wp_head ע"י סניפט 49143 (מטמון התמחור של התוסף, בלי קריאת API).
     אין cfg / הסל מתחת לסף Blender → השורה פשוט לא מוצגת. */
  function gmBpCartHtml(){
    var C=window.gmBpCfg;
    if(!C||!C.opts||!C.opts.length) return '';
    var logo=C.logo?'<img class="gm-bp-cart-logo skip-lazy" src="'+C.logo+'" alt="Blender" width="65" height="30" decoding="async" data-no-lazy="1">':'';
    return '<div class="gm-bp-cart" id="gmBpCart" hidden>'+logo+
      '<span class="gm-bp-cart-txt">או בעד <b class="gm-bp-cart-t">0</b> תשלומים החל מ־<b class="gm-bp-cart-v">₪0</b> לחודש'+
      '<span class="gm-bp-cart-sub">הוראת קבע ללא תפיסת מסגרת</span></span></div>';
  }
  function gmBpCartLine(sub){
    var el=document.getElementById('gmBpCart'); if(!el) return;
    var C=window.gmBpCfg;
    if(!C||!C.opts||!C.opts.length||!(sub>0)||sub<(C.min||1000)||(C.max&&sub>C.max)){ el.hidden=true; return; }
    var best=null,i,pay;
    for(i=0;i<C.opts.length;i++){
      pay=Math.ceil(sub/C.opts[i].T+sub/1000*C.opts[i].K);
      if(!best||pay<best.v) best={t:C.opts[i].T,v:pay};
    }
    if(!best){ el.hidden=true; return; }
    var t=el.querySelector('.gm-bp-cart-t'), v=el.querySelector('.gm-bp-cart-v');
    if(!t||!v){ el.hidden=true; return; }
    t.textContent=best.t; v.textContent='₪'+best.v.toLocaleString('en-US');
    el.hidden=false;
  }
  function render(c){
    if(!c||!c.totals) return;
    ensure();
    var items=document.getElementById('cartItems'); if(!items) return;
    var minor=c.totals.currency_minor_unit||0, count=0, list=c.items||[];
    if(!list.length){ items.innerHTML='<div class="cart-empty">הסל ריק</div>'; }
    else { items.innerHTML=list.map(function(it){
      count+=it.quantity;
      var img=(it.images&&it.images[0])?it.images[0].thumbnail:'';
      var vv=(it.variation||[]).map(function(v){return v.value;}).join(' · ');
      return '<div class="citem" data-key="'+it.key+'" data-pid="'+it.id+'"><img class="citem-img" src="'+img+'" alt="">'+
        '<div class="citem-main"><div class="citem-nm">'+esc(dec(it.name))+'</div>'+
        (vv?'<div class="citem-var">'+esc(dec(vv))+'</div>':'')+
        '<div class="citem-bottom"><div class="cqty"><button data-d="-1">−</button><span>'+it.quantity+'</span><button data-d="1">+</button></div>'+
        '<span class="citem-pr">'+money(it.totals.line_total,minor)+'</span></div></div>'+
        '<button class="citem-rm" data-key="'+it.key+'" aria-label="הסר"><svg viewBox="0 0 24 24" style="width:16px;height:16px;fill:none;stroke:currentColor;stroke-width:2"><line x1="6" y1="6" x2="18" y2="18"/><line x1="18" y1="6" x2="6" y2="18"/></svg></button></div>';
    }).join(''); }
    var subEl=document.getElementById('cartSubtotal'); if(subEl) subEl.textContent=money(+c.totals.total_items,minor);
    setCount(count);
    /* סף המשלוח החינם. ⚠️ 21/10/2026: היה 500 כאן בעוד כל שאר האתר אמר 499,
       ובוורדפרס הכלל היה 500+ — לקוח ב-499 ראה 'משלוח חינם' ושילם 29.
       אסי הוריד את הכלל ב-WooCommerce ל-499, וכאן מיושר אליו. */
    var sub=(+c.totals.total_items)/Math.pow(10,minor), TH=499, ship=document.getElementById('cartShip');
    /* הגיע מזאפ = משלוח חינם בכל סכום (אסי, 22/12/2026). השרת קובע (extensions.gm), לא אנחנו */
    var gmx=(c.extensions&&c.extensions.gm)||null, zapFree=!!(gmx&&+gmx.threshold<1&&gmx.qualifies);
    if(ship){
      if(zapFree||sub>=TH) ship.innerHTML='<b>קיבלת משלוח חינם!</b><div class="bar"><div class="fill" style="width:100%"></div></div>';
      else ship.innerHTML='עוד <b>‏₪'+(TH-sub).toLocaleString('en-US')+'</b> ותיהנו ממשלוח חינם<div class="bar"><div class="fill" style="width:'+Math.min(100,Math.round(sub/TH*100))+'%"></div></div>';
    }
    gmBpCartLine(sub);
    extras(list);
  }
  /* ══ תוספות + Green Care לפי הסל (אסי 07/08) ══════════════════════════
     שתי נקודות קצה ציבוריות לקריאה בלבד:
       gm-addons/v1/for-cart?ids=   → התוספות המשויכות למוצרים שבסל
       gm-services/v1/greencare?ids= → זכאות Green Care לכל מוצר (tiers+prices)
     נכשל / אין תוצאות ⇒ הפס נעלם (.no-rail) והכפתורים לא מוצגים. אפס שבירה. */
  function extras(list){
    var ids=(list||[]).map(function(it){return it.id;}).filter(Boolean).join(',');
    var side=document.getElementById('cartSideList'), drawer=document.getElementById('cartDrawer');
    if(!ids){ if(side)side.innerHTML=''; if(drawer)drawer.classList.add('no-rail'); return; }
    fetch('/wp-json/gm-addons/v1/for-cart?ids='+ids,{credentials:'same-origin'})
      .then(function(r){return r.json();}).then(function(d){ rail((d&&d.items)||[]); })
      .catch(function(){ rail([]); });
    window.gmGcFetch(ids.split(',')).then(function(m){ gcRender(m, list); }).catch(function(){});
  }
  function rail(items){
    var side=document.getElementById('cartSideList'), drawer=document.getElementById('cartDrawer');
    if(!side||!drawer) return;
    if(!items.length){ side.innerHTML=''; drawer.classList.add('no-rail'); return; }
    drawer.classList.remove('no-rail');
    side.innerHTML=items.map(function(a){
      return '<div class="acard" data-aid="'+a.id+'">'+
        '<img src="'+a.img+'" alt="" loading="lazy">'+
        '<div class="acard-n">'+esc(dec(a.name))+'</div>'+
        '<div class="acard-p">‏₪'+(+a.price).toLocaleString('en-US')+'</div>'+
        '<button class="aadd" type="button" data-aid="'+a.id+'" aria-label="הוספה לסל">+</button></div>';
    }).join('');
  }
  var GC_SHIELD='<svg class="ic" viewBox="0 0 24 24"><path d="M12 2.5 4.5 5.5v6c0 4.5 3.2 8 7.5 10 4.3-2 7.5-5.5 7.5-10v-6z"/><path d="M8.8 11.8l2.3 2.3 4.3-4.5"/></svg>';
  function gcRender(map, list){
    /* שורות Green Care שכבר בסל — מזוהות לפי שם הפריט (מוצר-העוגן) */
    var added=(list||[]).filter(function(it){return /green\s?care/i.test(dec(it.name||''));})
      .map(function(it){ return (dec(it.name||'')+' '+((it.item_data||[]).map(function(m){return m.value;}).join(' '))).toLowerCase(); });
    document.querySelectorAll('.citem').forEach(function(ci){
      var old=ci.nextElementSibling;
      while(old && (old.classList.contains('gcopts')||old.classList.contains('gcmore'))){ var nx=old.nextElementSibling; old.remove(); old=nx; }
      var pid=ci.getAttribute('data-pid'), conf=map[pid];
      if(!conf) return;
      var nm=window.gmGcShort(conf.name);
      var isAdded=added.some(function(t){return nm && t.indexOf(nm)>-1;});
      var rows='';
      if(conf.tiers&&conf.tiers.gc&&conf.prices.gc>0){
        rows+=btn(conf.pid||pid,'gc',conf.prices.gc,'Green Care','אחריות שנה שנייה מלאה',isAdded);
      }
      if(conf.tiers&&conf.tiers.gcp&&conf.prices.gcp>0){
        rows+=btn(conf.pid||pid,'gcp',conf.prices.gcp,'Green Care <b>+</b>','24 חודשים, כולל שברים ונזקי נוזלים',isAdded);
      }
      if(!rows) return;
      var wrap=document.createElement('div'); wrap.className='gcopts'; wrap.innerHTML=rows;
      ci.insertAdjacentElement('afterend', wrap);
      var more=document.createElement('a'); more.className='gcmore'; more.href='/green-care/';
      more.innerHTML='מה כלול בכל מסלול? <u>לפרטים המלאים</u>';
      wrap.insertAdjacentElement('afterend', more);
    });
  }
  function btn(pid,plan,price,title,sub,isAdded){
    return '<button class="gcopt'+(isAdded?' added':'')+'" type="button" data-gc="'+plan+'" data-pid="'+pid+'" data-price="'+price+'">'+
      GC_SHIELD+'<span class="gcopt-t">'+(isAdded?'':'הוספת ')+title+
      '<span>'+sub+'</span></span><span class="gcopt-p">+‏₪'+(+price).toLocaleString('en-US')+'</span></button>';
  }
  function open(){ ensure(); document.getElementById('cartDrawer').classList.add('open'); document.getElementById('cartOverlay').classList.add('open'); document.body.style.overflow='hidden'; get(1).then(render); }
  function close(){ var d=document.getElementById('cartDrawer'),o=document.getElementById('cartOverlay'); if(d)d.classList.remove('open'); if(o)o.classList.remove('open'); document.body.style.overflow=''; }
  function openWith(c){ ensure(); render(c);
    document.getElementById('cartDrawer').classList.add('open');
    document.getElementById('cartOverlay').classList.add('open');
    document.body.style.overflow='hidden'; }
  document.addEventListener('click',function(e){
    var t=e.target;
    if(t.closest('.cart-pill,.mcart')){ e.preventDefault(); open(); return; }
    /* "הוספה לסל" מכרטיסיות (בית/קטלוג): הוספה דרך Store API + פתיחת המיני-עגלה
       מיד — כמו בעמוד מוצר. נכשל? נופלים לניווט הרגיל של ?add-to-cart. */
    var atc=t.closest('a.card-btn');
    if(atc && !atc.classList.contains('opts') && /[?&]add-to-cart=\d+/.test(atc.getAttribute('href')||'')){
      e.preventDefault();
      if(atc.dataset.busy) return;
      var id=+(atc.getAttribute('href').match(/add-to-cart=(\d+)/)||[])[1];
      if(!id){ location.href=atc.href; return; }
      atc.dataset.busy='1'; var txt=atc.textContent; atc.textContent='מוסיף לסל…';
      op('add-item',{id:id,quantity:1}).then(function(c){
        delete atc.dataset.busy; atc.textContent=txt;
        if(c && c.items){ openWith(c); } else { location.href=atc.href; }
      }).catch(function(){ delete atc.dataset.busy; atc.textContent=txt; location.href=atc.href; });
      return;
    }
    var q=t.closest('.citem .cqty button');
    if(q){ var ci=q.closest('.citem'), d=+q.getAttribute('data-d'), cur=parseInt(ci.querySelector('.cqty span').textContent,10)+d;
      (cur<1?op('remove-item',{key:ci.getAttribute('data-key')}):op('update-item',{key:ci.getAttribute('data-key'),quantity:cur})).then(render); return; }
    var rm=t.closest('.citem-rm');
    if(rm){ op('remove-item',{key:rm.getAttribute('data-key')}).then(render); return; }
    /* + על תוספת בפס הצדדי */
    var aa=t.closest('.aadd');
    if(aa && !aa.classList.contains('done')){
      var aid=+aa.getAttribute('data-aid'); if(!aid) return;
      aa.disabled=true; aa.textContent='…';
      op('add-item',{id:aid,quantity:1}).then(function(c){ if(c&&c.items) render(c); else { aa.disabled=false; aa.textContent='+'; } })
        .catch(function(){ aa.disabled=false; aa.textContent='+'; });
      return;
    }
    /* בחירת מסלול Green Care — נשמר דרך אותו נתיב של עמוד המוצר
       (admin-ajax gm_svc_greencare), שכבר יודע לצרף שורה למכשיר שבסל. */
    var gc=t.closest('.gcopt');
    if(gc && !gc.classList.contains('added')){
      var fd=new FormData();
      fd.append('action','gm_svc_greencare');
      fd.append('plan',gc.getAttribute('data-gc'));
      fd.append('product_id',gc.getAttribute('data-pid'));
      fd.append('price',gc.getAttribute('data-price'));
      gc.style.opacity='.6';
      fetch('/wp-admin/admin-ajax.php',{method:'POST',credentials:'same-origin',body:fd})
        .then(function(r){return r.json();})
        .then(function(){ gc.style.opacity=''; get(1).then(render); })
        .catch(function(){ gc.style.opacity=''; });
      return;
    }
  });
  function init(){ ensure(); get().then(render); }
  if(document.readyState!=='loading') init(); else document.addEventListener('DOMContentLoaded',init);
})();

(function () {
  if (window.__gmCartV2) return; window.__gmCartV2 = 1;
  var API='/wp-json/wc/store/v1/cart', nonce=null, tmr=null;
  var CSS=[
   '.cart-drawer.gmv2{width:min(96vw,740px)!important;display:grid!important;grid-template-columns:minmax(0,1fr) minmax(0,240px);flex-direction:unset!important;overflow:hidden;}',
   '.cart-drawer.gmv2.no-rail{width:min(93vw,450px)!important;grid-template-columns:minmax(0,1fr);}',
   '.cart-drawer.gmv2.no-rail .cart-side{display:none;}',
   '.cart-main{display:flex;flex-direction:column;min-width:0;min-height:0;overflow:hidden;}',
   '.cart-side{background:var(--alt,#f5f7f6);border-inline-end:1px solid var(--line,#e6eae8);display:flex;flex-direction:column;min-width:0;min-height:0;overflow:hidden;}',
   '.side-h{padding:15px 14px 11px;flex:none;text-align:center;}',
   '.side-h b{display:block;font-size:.87rem;font-weight:900;line-height:1.35;}',
   '.side-h small{display:block;color:var(--ink2,#5c666d);font-size:.72rem;font-weight:600;line-height:1.35;margin-top:4px;}',
   '.side-scroll{flex:1;min-height:0;overflow-y:auto;-webkit-overflow-scrolling:touch;padding:0 12px 14px;}',
   '.acard{background:var(--surface,#fff);border:1px solid var(--line,#e6eae8);border-radius:14px;padding:10px 10px 11px;margin-bottom:8px;text-align:center;transition:border-color .15s,box-shadow .15s;}',
   '.acard:hover{border-color:#bfe0cb;box-shadow:0 3px 12px rgba(17,20,23,.06);}',
   '.acard.sk{pointer-events:none;}',
   '.skimg{width:88px;height:88px;margin:0 auto 8px;border-radius:12px;}',
   '.skln{height:11px;border-radius:6px;margin:6px auto;width:80%;}',
   '.skln.s{width:45%;height:14px;}',
   '.skimg,.skln{background:linear-gradient(90deg,#eef1f0 25%,#e2e7e5 37%,#eef1f0 63%);background-size:400% 100%;animation:gmsk 1.2s ease-in-out infinite;}',
   '@keyframes gmsk{0%{background-position:100% 50%}100%{background-position:0 50%}}',
   '.acard img{width:88px;height:88px;object-fit:contain;display:block;margin:0 auto 6px;}',
   '.acard-n{font-size:.74rem;font-weight:700;line-height:1.28;color:var(--ink,#111417);display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:1.9em;}',
   '.acard-row{display:flex;flex-direction:column;align-items:center;gap:7px;margin-top:7px;}',
   '.acard-p{font-weight:900;font-size:.95rem;}',
   '.aadd{width:28px;height:28px;border-radius:50%;border:none;background:var(--accent,#149c40);color:#fff;font:700 17px/1 system-ui,sans-serif;cursor:pointer;display:flex;align-items:center;justify-content:center;padding:0;flex:none;}',
   '.aadd[disabled]{opacity:.55;cursor:default;}',
   '.aadd:hover,.aadd:focus,.aadd:active{background:#0f8235!important;color:#fff!important;}',
   '.aadd.done:hover,.aadd.done:focus{background:var(--accent-soft,#e7f6ec)!important;color:#0e5c2b!important;}',
   '.aadd.done{background:var(--accent-soft,#e7f6ec);color:#0e5c2b;font-size:1rem;}',
   /* תמונות פריטי הסל — בלי מסגרת/רקע, כמו GoMobile (אסי 09/08) */
   '.cart-drawer.gmv2 .citem-img{border:none!important;background:transparent!important;padding:0!important;border-radius:10px;}',
   /* פס התוספות: מחיר מחוק, תו חיסכון ובורר צבע שנפתח בלחיצה על + */
   '.cart-drawer.gmv2 .acard-p s{color:var(--ink2,#5c666d);font-weight:700;font-size:.8rem;margin-inline-end:5px}',
   '.cart-drawer.gmv2 .acard-save{display:block;text-align:center;background:var(--accent-soft,#e7f6ec);color:#0e5c2b;border:1px solid #149c40;border-radius:99px;padding:0 7px;margin:4px auto 0;width:fit-content;font-size:.66rem;font-weight:800}',
   '.cart-drawer.gmv2 .acard-sw{display:flex;flex-wrap:nowrap;gap:7px;justify-content:center;margin-top:8px;overflow-x:auto;scrollbar-width:none}',
   '.cart-drawer.gmv2 .acard-sw::-webkit-scrollbar{display:none}',
   '.cart-drawer.gmv2 .asw{width:18px;height:18px;min-width:18px;flex:0 0 auto;padding:0;border-radius:50%;cursor:pointer;border:1px solid rgba(17,20,23,.22);box-shadow:0 1px 2px rgba(17,20,23,.08);transition:transform .12s}',
   '.cart-drawer.gmv2 .asw:hover{transform:scale(1.12)}',
   '.cart-drawer.gmv2 .asw-t{width:auto;height:auto;min-width:0;border-radius:99px;padding:2px 8px;background:#fff;color:var(--ink2,#5c666d);font:inherit;font-size:.68rem;font-weight:800;border:1.5px solid var(--line,#e6eae8)}',
   '.cart-drawer.gmv2 .acard.open{border-color:#bfe0cb}',
   '.cart-drawer.gmv2 .citem.gmghost{opacity:.7}',
   /* חלון מידע Green Care — נפתח מעל המגירה, בלי לצאת מהסל */
   '#gmGcInfo{position:fixed;inset:0;z-index:200;display:none;align-items:center;justify-content:center;padding:18px}',
   '#gmGcInfo.on{display:flex}',
   '#gmGcInfo .gi-back{position:absolute;inset:0;background:rgba(10,14,12,.55)}',
   '#gmGcInfo .gi-box{position:relative;background:#fff;border-radius:18px;width:min(100%,460px);max-height:min(86vh,760px);display:flex;flex-direction:column;overflow:hidden;box-shadow:0 22px 60px rgba(17,20,23,.3)}',
   '#gmGcInfo .gi-head{display:flex;align-items:center;gap:10px;padding:15px 18px;border-bottom:1px solid var(--line,#e6eae8);flex:none}',
   '#gmGcInfo .gi-head b{font-size:1rem;font-weight:900}',
   '#gmGcInfo .gi-head .ic{width:20px;height:20px;fill:none;stroke:#149c40;stroke-width:1.6;stroke-linecap:round;stroke-linejoin:round}',
   '#gmGcInfo .gi-x{margin-inline-start:auto;width:30px;height:30px;border:none;border-radius:50%;background:#f2f5f3;cursor:pointer;font-size:1rem;line-height:1}',
   '#gmGcInfo .gi-body{padding:16px 18px 18px;overflow-y:auto;-webkit-overflow-scrolling:touch}',
   '#gmGcInfo h4{margin:0 0 3px;font-size:1.02rem;font-weight:900}',
   '#gmGcInfo .gi-sub{margin:0 0 14px;color:var(--ink2,#5c666d);font-size:.82rem;line-height:1.45}',
   '#gmGcInfo .gi-plan{border:1.5px solid var(--line,#e6eae8);border-radius:14px;padding:13px 14px;margin-bottom:11px}',
   '#gmGcInfo .gi-ph{display:flex;align-items:center;justify-content:space-between;gap:10px;font-weight:900}',
   '#gmGcInfo .gi-pp{color:#149c40;font-weight:900;white-space:nowrap}',
   '#gmGcInfo .gi-per{color:var(--ink2,#5c666d);font-size:.8rem;margin:2px 0 9px}',
   '#gmGcInfo .gi-badge{display:inline-block;background:#e7f6ec;color:#0e5c2b;border-radius:99px;padding:2px 8px;font-size:.7rem;font-weight:800;margin-inline-start:6px}',
   '#gmGcInfo ul{list-style:none;margin:0;padding:0;display:grid;gap:7px}',
   '#gmGcInfo li{display:flex;gap:8px;align-items:flex-start;font-size:.83rem;line-height:1.4}',
   '#gmGcInfo li svg{width:15px;height:15px;flex:none;margin-top:2px;fill:none;stroke:#149c40;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}',
   '#gmGcInfo li.no{color:var(--ink2,#5c666d)}',
   '#gmGcInfo li.no svg{stroke:#98a2a8}',
   '#gmGcInfo .gi-add{margin-top:11px;width:100%;border:1.5px solid #149c40;background:#fff;color:#149c40!important;border-radius:99px;padding:9px;font-weight:800;font-size:.85rem;cursor:pointer}',
   '#gmGcInfo .gi-add:hover{background:#e7f6ec!important;color:#0e5c2b!important}',
   '#gmGcInfo .gi-add.on{background:#149c40!important;color:#fff!important}',
   '#gmGcInfo .gi-note{background:#f7f9f8;border-radius:12px;padding:11px 12px;font-size:.78rem;line-height:1.5;color:var(--ink2,#5c666d)}',
   '#gmGcInfo .gi-note b{color:var(--ink,#111417)}',
   '#gmGcInfo .gi-tak{margin-top:10px;font-size:.74rem;color:var(--ink2,#5c666d);line-height:1.5}',
   '.cart-drawer.gmv2 .citem.gmghost .cqty{opacity:.5}',
   '.cart-clear{display:inline-flex;align-items:center;gap:6px;margin-inline-start:auto;background:none;border:none;font:inherit;font-size:.82rem;font-weight:700;color:var(--ink2,#5c666d);cursor:pointer;padding:6px 8px;border-radius:10px;}',
   '.cart-clear:hover,.cart-clear:focus{background:var(--alt,#f5f7f6)!important;color:var(--deal,#e2551f)!important;}',
   '.cart-clear svg{width:17px;height:17px;fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round;}',
   '.cart-drawer.gmv2 .cart-head .mclose{margin-inline-start:8px;}',
   '.gcopts{display:grid;grid-template-columns:1fr;gap:7px;margin:14px 0 8px;width:66%;}',
   '.gcopt{display:flex;align-items:center;gap:9px;background:var(--surface,#fff);border:1.5px solid var(--line,#e6eae8);border-radius:13px;padding:10px 12px;cursor:pointer;font-family:inherit;text-align:start;width:100%;}',
   '.gcopt:hover,.gcopt:focus,.gcopt:active,.gcopt:focus-visible{background:var(--surface,#fff)!important;color:var(--ink,#111417)!important;border-color:#9ad7b0!important;box-shadow:0 2px 10px rgba(20,156,64,.10)!important;}',
   '.gcopt.added:hover,.gcopt.added:focus,.gcopt.added:active{background:var(--accent-soft,#e7f6ec)!important;border-color:var(--accent,#149c40)!important;}',
   '.gcopt:hover .gcopt-t,.gcopt:hover .gcopt-p,.gcopt:hover .gcopt-t span{color:inherit!important;}',
   '.gcopt .ic{width:17px;height:17px;flex:none;fill:none;stroke:var(--accent,#149c40);stroke-width:1.9;}',
   '.gcopt-t{font-size:.8rem;font-weight:800;line-height:1.25;color:var(--ink,#111417);}',
   '.gcopt-t span{display:block;font-weight:600;color:var(--ink2,#5c666d);font-size:.72rem;margin-top:1px;}',
   '.gcopt-p{margin-inline-start:auto;font-weight:900;font-size:.85rem;white-space:nowrap;}',
   '.gcopt.added{border-color:var(--accent,#149c40);background:var(--accent-soft,#e7f6ec);}',
   '.gcmore{display:block;margin:0 0 14px;font-size:.72rem;color:var(--ink2,#5c666d);text-decoration:none;}',
   /* רצועת הכניסה וכפתור החזרה שייכים למובייל בלבד */
   '.gm-side-cta{display:none;}',
   '.side-back{display:none;}',
   /* ── מובייל: אין מקום לעמודה שנייה ⇒ שלב נפרד (כמו GoMobile): רצועת
      כניסה מעל הפוטר, ומסך תוספות שנפתח מעל הסל עם "חזרה לסל". הפוטר
      (סכום + מעבר לתשלום) נשאר גלוי — bottom מחושב ב-JS לפי גובהו. ── */
   '@media(max-width:820px){',
   '.cart-drawer.gmv2,.cart-drawer.gmv2.no-rail{width:min(93vw,430px)!important;grid-template-columns:minmax(0,1fr);}',
   '.cart-drawer.gmv2 .cart-side{position:absolute;inset-inline:0;top:0;bottom:0;transform:translateX(105%);transition:transform .28s ease;z-index:6;border:0;background:var(--bg,#fff);}',
   '.cart-drawer.gmv2.side-open .cart-side{transform:none;}',
   /* בתוך מסך התוספות אין טעם בפס שמוביל אליו (אסי, 09/08) */
   '.cart-drawer.gmv2.side-open .gm-side-cta{display:none!important;}',
   '.side-back{direction:rtl;justify-content:flex-start;}',
   /* ⛔ ווידג'ט ה-WhatsApp הצף יושב מעל "מעבר לתשלום" — לחיצה ליד הכפתור
      פותחת WhatsApp במקום לצ'קאאוט. מוסתר כל עוד הסל פתוח (אסי, 09/08). */
   'html.gm-cart-open .chaty-widget,html.gm-cart-open #chaty-widget-0{opacity:0!important;pointer-events:none!important;transition:opacity .15s;}',
   '.cart-drawer.gmv2.no-rail .cart-side{display:flex;}',
   '.side-back{display:flex!important;align-items:center;gap:8px;background:none;border:none;font:inherit;font-weight:900;font-size:1rem;color:var(--ink,#111417);padding:16px 18px 10px;cursor:pointer;width:100%;}',
   '.side-back svg{width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:2.2;stroke-linecap:round;}',
   '.gm-side-cta{display:flex!important;align-items:center;gap:10px;width:100%;background:var(--accent-soft,#e7f6ec);border:none;border-radius:14px;padding:12px 14px;margin:0 0 12px;font:inherit;font-weight:800;color:#0e5c2b;cursor:pointer;text-align:start;}',
   '.gm-side-cta i{margin-inline-start:auto;font-style:normal;font-weight:900;}',
   '.acard{display:flex;align-items:center;gap:12px;text-align:start;padding:10px;}',
   '.acard img{width:64px;height:64px;margin:0;}',
   '.acard-n{min-height:0;}',
   '.acard-p{margin:0;font-size:.95rem;}',
   '.acard-row{margin:0;flex:none;flex-direction:row;gap:12px;}',
   '.aadd{margin:0;flex:none;}',
   '}'
  ].join('');
  var BACK='<button class="side-back" id="cartSideBack" type="button" hidden>'+
    '<svg viewBox="0 0 24 24"><path d="M9 6l6 6-6 6"/></svg> חזרה לסל קניות</button>';
  var SIDE='<div class="cart-side" id="cartSide">'+BACK+'<div class="side-h"><b>שווה להוסיף עכשיו 🚀</b>'+
    '<small>האביזרים שמתאימים למכשירים שבסל</small></div><div class="side-scroll" id="cartSideList"></div></div>';
  var SHIELD='<svg class="ic" viewBox="0 0 24 24"><path d="M12 2.5 4.5 5.5v6c0 4.5 3.2 8 7.5 10 4.3-2 7.5-5.5 7.5-10v-6z"/><path d="M8.8 11.8l2.3 2.3 4.3-4.5"/></svg>';
  function esc(s){var d=document.createElement('div');d.textContent=(s==null?'':s);return d.innerHTML;}
  function dec(s){var t=document.createElement('textarea');t.innerHTML=(s==null?'':String(s));return t.value;}
  function style(){ if(document.getElementById('gm-cart-v2')) return;
    var st=document.createElement('style'); st.id='gm-cart-v2'; st.textContent=CSS;
    (document.body||document.head).appendChild(st); }
  var TRASH='<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16"/><path d="M9.5 7V5.2A1.2 1.2 0 0 1 10.7 4h2.6a1.2 1.2 0 0 1 1.2 1.2V7"/><path d="M6.5 7l.9 12.1A1.5 1.5 0 0 0 8.9 20.5h6.2a1.5 1.5 0 0 0 1.5-1.4L17.5 7"/><path d="M10.5 11v6M13.5 11v6"/></svg>';
  /* "ריקון סל" בכותרת (אסי 09/08) — אייקון SVG מהסט שלנו, לא אמוג'י */
  function headerClear(d){
    var head=d.querySelector('.cart-head'); if(!head || head.querySelector('.cart-clear')) return;
    var b=document.createElement('button');
    b.type='button'; b.className='cart-clear'; b.id='cartClear';
    b.innerHTML=TRASH+'<span>ריקון סל</span>';
    var x=head.querySelector('.mclose');
    if(x){ head.insertBefore(b, x); } else { head.appendChild(b); }
  }
  /* ריקון הסל: קריאה אחת שמוחקת הכל במקום שרשרת הסרות.
     הישן הסיר פריט-אחר-פריט בטור (1.3 שנ' לכל אחד) עם nonce ישן — ולכן
     לקח 20-30 שניות ולפעמים השאיר פריט (אסי, 09/08). */
  var clearedAt=0;
  function wipeDom(){
    clearedAt=now();          /* חלון שבו תשובת שרת ישנה לא מחזירה תוכן */
    var box=document.getElementById('cartItems');
    if(box) box.innerHTML='<div class="cart-empty">הסל ריק</div>';
    var e=subEl(); if(e) e.textContent=money(0);
    setCount(0); rail([],[]); gcPend={}; RAIL_ADDED={}; sideCount(0);
    var d=document.getElementById('cartDrawer'); if(d) d.classList.add('no-rail');
  }
  function clearCart(){
    var b=document.getElementById('cartClear'); if(b){ b.disabled=true; b.style.opacity='.5'; }
    wipeDom();                                  /* מיידי — לפני השרת */
    cIds=''; cAdd=null; cGc=null; cAll=[];
    var done=function(){ if(b){ b.disabled=false; b.style.opacity=''; } refresh(); burst(); };
    /* Store API תומך במחיקת כל הפריטים בבת אחת */
    return fetch(API+'/items',{method:'DELETE',credentials:'same-origin',
        headers:{'Content-Type':'application/json','Nonce':nonce}})
      .then(function(r){ nonce=r.headers.get('Nonce')||nonce; return r.ok?null:'fallback'; })
      .catch(function(){ return 'fallback'; })
      .then(function(){ return sweep(2); })     /* אימות + ניקוי שאריות */
      .then(done, done);
  }
  /* מוודא שהסל באמת ריק; מסיר שאריות במקביל, עם nonce טרי */
  function sweep(tries){
    return get(1).then(function(c){
      var left=(c&&c.items)||[];
      if(!left.length || tries<=0) return;
      return Promise.all(left.map(function(it){
        return fetch(API+'/remove-item',{method:'POST',credentials:'same-origin',
          headers:{'Content-Type':'application/json','Nonce':nonce},body:JSON.stringify({key:it.key})});
      })).then(function(){ return sweep(tries-1); });
    });
  }
  function upgrade(d){
    if(d.querySelector('.cart-main')){          /* נוצר ע"י המודול הרגיל */
      d.classList.add('gmv2'); headerClear(d);
      if(!d.querySelector('.cart-side')) d.insertAdjacentHTML('beforeend', SIDE);
      return d.querySelector('.cart-main');
    }
    var main=document.createElement('div'); main.className='cart-main';
    while(d.firstChild) main.appendChild(d.firstChild);
    d.appendChild(main); d.insertAdjacentHTML('beforeend', SIDE);
    /* ⛔ ה-CSS של v2 ממוקד ל-.gmv2 — נוסף רק כאן, אחרי שהמבנה באמת שודרג.
       (08/08: הזרקת grid למגירה עם מבנה ישן שברה את הפריסה בעמודי מוצר.) */
    d.classList.add('gmv2'); d.classList.add('no-rail');
    headerClear(d);
    return main;
  }
  function get(force){ return window.gmCartGet(force).then(function(c){nonce=window.gmCartNonce;return c;}); }
  /* ⛔ חובה לבדוק את הסטטוס: תשובת 400 (למשל מוצר עם וריאציות בלי בחירה)
     חזרה כ-JSON תקין, התצוגה המיידית סימנה ✓ והשורה "נוספה" — בלי שכלום
     נכנס לסל באמת (אסי, 10/08: "יש וי אבל הם לא בעגלה"). */
  function add(id, variation){
    var body={id:id, quantity:1};
    if(variation && variation.length) body.variation=variation;
    var run = nonce ? Promise.resolve(nonce) : get().then(function(){return nonce;});
    return run.then(function(n){ return fetch(API+'/add-item',{method:'POST',credentials:'same-origin',
      headers:{'Content-Type':'application/json','Nonce':n},body:JSON.stringify(body)}); })
      .then(function(r){
        nonce=r.headers.get('Nonce')||nonce;
        return r.json().catch(function(){ return {}; }).then(function(j){
          if(!r.ok){ throw new Error((j && (j.message||j.code)) || ('add ' + r.status)); }
          return j;
        });
      });
  }
  /* רענון עמודת הסל עצמה — המודול האפוי חושף וו ציבורי; בלעדיו המשתמש היה
     רואה את התוספת רק אחרי רענון עמוד (אסי, 09/08). */
  function refresh(){ try{ if(typeof window.gmCartRefresh==='function') window.gmCartRefresh(); }catch(e){}
    /* הרענון בונה מחדש את שורות הסל ומוחק את בלוקי המסלולים — מציירים
       אותם מיד מהמטמון כדי שלא ייווצר רגע ריק (אסי, 09/08). */
    var re=function(){ hideGcDom(); dropGhosts(); if(cGc) gcRender(cGc, cAll); };
    re(); setTimeout(re,60); setTimeout(re,250); setTimeout(re,700); }
  /* הסרת שורת Green Care המשויכת למכשיר (מזוהה לפי שם המכשיר ב-item_data) */
  function gcRemove(pid){
    return get(1).then(function(c){
      var items=(c&&c.items)||[], phone=null, line=null;
      items.forEach(function(it){ if(String(it.id)===String(pid)) phone=dec(it.name||''); });
      var key=(phone||'').toLowerCase().slice(0,14);
      items.forEach(function(it){
        if(!/green ?care/i.test(dec(it.name||''))) return;
        var txt=((it.item_data||[]).map(function(m){return m.value;}).join(' ')).toLowerCase();
        if(!line && (!key || txt.indexOf(key)>-1 || items.filter(function(x){return /green ?care/i.test(dec(x.name||''));}).length===1)) line=it.key;
      });
      if(!line) return null;
      return fetch(API+'/remove-item',{method:'POST',credentials:'same-origin',
        headers:{'Content-Type':'application/json','Nonce':nonce},body:JSON.stringify({key:line})});
    });
  }
  /* שלד טעינה: המשתמש רואה מיד שמשהו נטען, במקום 'כלום' לכמה שניות */
  function skeleton(){
    var box=document.getElementById('cartSideList'), d=document.getElementById('cartDrawer');
    if(!box||!d||box.children.length) return;   /* שלד רק לציור הראשון */
    d.classList.remove('no-rail');
    box.innerHTML='<div class="acard sk"><div class="skimg"></div><div class="skln"></div><div class="skln s"></div></div>'.repeat(3);
  }
  function rail(items, inCart){
    var box=document.getElementById('cartSideList'), d=document.getElementById('cartDrawer');
    if(!box||!d) return;
    if(!items.length){ box.innerHTML=''; box.removeAttribute('data-sig'); d.classList.add('no-rail'); cta(0); return; }
    d.classList.remove('no-rail'); cta(items.length);
    var sig=items.map(function(a){return a.id+':'+(inCart.indexOf(+a.id)>-1?1:0);}).join(',');
    if(box.getAttribute('data-sig')===sig) return;    /* אותו תוכן ⇒ בלי הבהוב */
    box.setAttribute('data-sig',sig);
    box.innerHTML=items.map(function(a){
      var has=inCart.indexOf(+a.id)>-1;
      var price='‏₪'+(+a.price).toLocaleString('en-US');
      if(a.was) price='<s>‏₪'+(+a.was).toLocaleString('en-US')+'</s> '+price;
      /* ⛔ מוצר עם וריאציות: אי אפשר להוסיף בלי צבע. הבורר נפתח רק בלחיצה
         על + — לא מעמיסים את הפס מראש (אסי, 10/08). */
      var vars=(a.vars&&a.vars.length)?a.vars:null;
      return '<div class="acard'+(vars?' hasv':'')+'" data-aid="'+a.id+'">'+
        '<img src="'+a.img+'" alt="" loading="lazy">'+
        '<div class="acard-n">'+esc(dec(a.name))+'</div>'+
        (a.pct?'<span class="acard-save">חסוך '+a.pct+'%</span>':'')+
        '<div class="acard-row"><span class="acard-p">'+price+'</span>'+
        '<button class="aadd'+(has?' done':'')+'" type="button" data-aid="'+a.id+'"'+(has?' disabled':'')+
        ' aria-label="הוספה לסל">'+(has?'✓':'+')+'</button></div>'+
        (vars?'<div class="acard-sw" hidden>'+vars.map(function(v){
          return v.hex
            ? '<button type="button" class="asw" data-vid="'+v.id+'" data-attrs="'+
              esc(JSON.stringify(v.attrs||{}))+'" style="background:'+esc(v.hex)+
              '" title="'+esc(v.label)+'" aria-label="'+esc(v.label)+'"></button>'
            : '<button type="button" class="asw asw-t" data-vid="'+v.id+'" data-attrs="'+
              esc(JSON.stringify(v.attrs||{}))+'">'+esc(v.label)+'</button>';
        }).join('')+'</div>':'')+
        '</div>';
    }).join('');
  }
  /* כמה תוספות כבר בסל — נכתב בכותרת שלב התוספות (אסי, 09/08) */
  /* ⚠️ לא לספור מתוך הפס: for-cart מסנן תוספות שכבר בסל, ולכן הספירה שם
     תמיד 0. סופרים את מה שהלקוח הוסיף בפועל מהפס. */
  var RAIL_ADDED={};
  function sideCount(n){
    var h=document.querySelector('#cartSide .side-h small'); if(!h) return;
    var base='האביזרים שמתאימים למכשירים שבסל';
    var txt=n?(base+' · נבחרו '+n):base;
    if(h.textContent!==txt) h.textContent=txt;
  }
  /* רצועת הכניסה למסך התוספות — מוצגת רק במובייל (CSS) ורק כשיש תוספות */
  function cta(n){
    var foot=document.querySelector('#cartDrawer .cart-foot'); if(!foot) return;
    var b=document.getElementById('gmSideCta');
    if(!n){ if(b) b.remove(); return; }
    if(!b){ b=document.createElement('button'); b.id='gmSideCta'; b.type='button'; b.className='gm-side-cta';
      foot.insertAdjacentElement('afterbegin', b); }
    b.innerHTML='🚀 שווה להוסיף עכשיו <i>'+n+' אביזרים ›</i>';
  }
  function sideOpen(on){
    var d=document.getElementById('cartDrawer'); if(!d) return;
    d.classList.toggle('side-open', !!on);
    var back=document.getElementById('cartSideBack'); if(back) back.hidden=!on;
    var side=document.getElementById('cartSide'), foot=document.querySelector('#cartDrawer .cart-foot');
    if(side&&foot&&window.matchMedia('(max-width:820px)').matches){
      side.style.bottom = on ? (foot.getBoundingClientRect().height+'px') : '';
    } else if(side){ side.style.bottom=''; }
  }
  function gcBtn(pid,plan,price,title,sub,added){
    return '<button class="gcopt'+(added?' added':'')+'" type="button" data-gc="'+plan+'" data-pid="'+pid+
      '" data-price="'+price+'" data-title="'+title+'" data-sub="'+sub+'">'+gcInner(title,sub,price,added)+'</button>';
  }
  function gcInner(title,sub,price,added){
    return SHIELD+'<span class="gcopt-t">'+(added?title+' נוסף להזמנה':'הוספת '+title)+
      '<span>'+sub+'</span></span><span class="gcopt-p">+‏₪'+(+price).toLocaleString('en-US')+'</span>';
  }
  /* ציור מיידי של מצב הבחירה — בלי להמתין לשרת (אסי, 09/08) */
  function gcPaint(btn, added){
    btn.classList.toggle('added', !!added);
    btn.innerHTML=gcInner(btn.getAttribute('data-title'), btn.getAttribute('data-sub'),
                          btn.getAttribute('data-price'), added);
  }
  /* ⛔ שורת Green Care לא מוצגת כפריט נפרד בסל: הכרטיסייה המסומנת היא הביטוי
     של התוספת (אסי, 09/08). השורה נשארת ב-WooCommerce לצורך חיוב, ולכן
     סכום הביניים כולל אותה — רק התצוגה הכפולה יורדת. גם המונה מתוקן. */
  /* ⚠️ כתיבה רק כשהערך שונה: המונה יושב בתוך המגירה, וכתיבה חוזרת יוצרת
     מוטציה → מאזין → כתיבה … לולאה שמקפיאה את הדפדפן (09/08). */
  function setCount(n){
    n=String(n);
    document.querySelectorAll('.cart-count-n').forEach(function(e){ if(e.textContent!==n) e.textContent=n; });
    var pill=document.querySelector('.cart-pill');
    if(pill && pill.getAttribute('data-n')!==n){
      pill.setAttribute('data-n',n);
      var svg=pill.querySelector('svg'); pill.innerHTML=(svg?svg.outerHTML:'')+' הסל שלי ('+n+')';
    }
    var mb=document.querySelector('.mcart-b'); if(mb && mb.textContent!==n) mb.textContent=n;
  }
  /* ⛔ שורת Green Care לא מוצגת בסל — הסימון על הכרטיסייה הוא הביטוי היחיד
     (אסי, 09/08: "כל הסקשין שמתווסף אני לא מעוניין").
     ההסתרה מונעת-DOM ולא מונעת-API: סקריפט העמוד מצייר את השורה אחרי
     תשובת הסל, ולכן הסתרה לפי נתוני API לבדה החזירה את השורה למסך. */
  /* ══ תצוגה מיידית ══════════════════════════════════════════════
     כל קריאה לשרת כאן עולה 1.2–2.6 שניות, והשרשור שלהן הרגיש כמו 10–15
     (אסי, 09/08: "זה לא חוויה נעימה לחכות לראות שמשהו קורה").
     לכן: הסכום והשורה נכנסים ברגע הלחיצה, והשרת מתעדכן מאחורי הקלעים
     ומיישר את המספרים כשהוא חוזר. */
  function money(n){ return '‏₪'+Math.round(n).toLocaleString('en-US'); }
  function subEl(){ return document.querySelector('#cartDrawer .cs-amt, #cartSubtotal'); }
  function bumpSub(delta){
    var e=subEl(); if(!e) return;
    var cur=parseFloat((e.textContent||'').replace(/[^0-9.]/g,''))||0;
    e.textContent=money(Math.max(0,cur+delta));
  }
  function bumpCount(delta){
    var e=document.querySelector('#cartDrawer .cart-count-n');
    setCount(Math.max(0,(parseInt(e&&e.textContent,10)||0)+delta));
  }
  /* שורת פריט זמנית — נמחקת ברגע שהשורה האמיתית מגיעה מהשרת */
  /* הוספה מהפס (עם וריאציה או בלי) — כולל החזרת המצב בכישלון אמיתי */
  function railAdd(card, vid, attrsJson){
    if(!card) return;
    var aa=card.querySelector('.aadd');
    var info={ name:(card.querySelector('.acard-n')||{}).textContent||'',
               img:(card.querySelector('img')||{}).src||'',
               price:parseFloat(((card.querySelector('.acard-p')||{}).textContent||'')
                 .replace(/.*₪/,'').replace(/[^0-9.]/g,''))||0 };
    var variation=[];
    try{ var o=JSON.parse(attrsJson||'{}');
      Object.keys(o).forEach(function(k){ if(o[k]!=='' && o[k]!=null)
        variation.push({attribute:k, value:String(o[k])}); });
    }catch(err){}
    var swbox=card.querySelector('.acard-sw');
    if(swbox){ swbox.hidden=true; card.classList.remove('open'); }
    if(aa){ aa.disabled=true; aa.classList.add('done'); aa.textContent='✓'; }
    RAIL_ADDED[vid]=1; sideCount(Object.keys(RAIL_ADDED).length);
    ghost(info); bumpSub(info.price); bumpCount(1);
    add(vid, variation).then(function(){ refresh(); burst(); })
      .catch(function(){
        if(aa){ aa.disabled=false; aa.classList.remove('done'); aa.textContent='+'; }
        delete RAIL_ADDED[vid]; sideCount(Object.keys(RAIL_ADDED).length);
        bumpSub(-info.price); bumpCount(-1); dropGhosts();
        if(swbox){ swbox.hidden=false; card.classList.add('open'); }
      });
  }
  function ghost(a){
    var box=document.getElementById('cartItems'); if(!box) return;
    var em=box.querySelector('.cart-empty'); if(em) em.remove();
    var row=document.createElement('div'); row.className='citem gmghost';
    row.setAttribute('data-nm', a.name);
    row.innerHTML='<img class="citem-img" src="'+a.img+'" alt="">'+
      '<div class="citem-main"><div class="citem-nm">'+esc(a.name)+'</div>'+
      '<div class="citem-bottom"><div class="cqty"><button type="button" disabled>−</button>'+
      '<span>1</span><button type="button" disabled>+</button></div>'+
      '<span class="citem-pr">'+money(a.price)+'</span></div></div>';
    box.appendChild(row);
    setTimeout(function(){ if(row.parentNode) row.remove(); }, 20000);  /* רשת ביטחון */
  }
  /* מסירים רק כשהשורה האמיתית כבר על המסך — אחרת נוצר ריצוד */
  function dropGhosts(){
    var real=[].slice.call(document.querySelectorAll('#cartDrawer .citem:not(.gmghost) .citem-nm'))
      .map(function(e){return (e.textContent||'').trim();});
    document.querySelectorAll('#cartDrawer .gmghost').forEach(function(g){
      var nm=(g.getAttribute('data-nm')||'').trim();
      if(real.indexOf(nm)>-1) g.remove();
    });
  }
  /* מה שהמשתמש בחר עכשיו גובר על תשובת השרת עד שהיא מדביקה אותו —
     אחרת סנכרון שרץ באמצע מוחק את הסימון שנצבע בלחיצה (אסי, 09/08). */
  var gcPend={};
  function gcWant(pid,want,plan){ gcPend[pid]={w:!!want,t:now(),plan:plan||''}; }
  function now(){ return (window.performance&&performance.now)?performance.now():+new Date(); }
  function gcResolve(pid,isAdded){
    var p=gcPend[pid]; if(!p) return isAdded;
    if(p.w===isAdded){ delete gcPend[pid]; return isAdded; }
    if(now()-p.t<15000) return p.w;
    delete gcPend[pid]; return isAdded;
  }
  /* ציור מיידי של הבלוקים ברגע שרשימת השורות נבנתה מחדש — בלי להמתין
     לסנכרון (שעולה ~2.6 שניות). מוגן מכניסה חוזרת: gcRender עצמו כותב
     לתוך התת-עץ שעליו מאזינים. */
  var gcBusy=false, gcLast=0;
  function gcRepaint(){
    if(gcBusy||!cGc) return;
    var t=(window.performance&&performance.now)?performance.now():+new Date();
    if(t-gcLast<150) return; gcLast=t;
    gcBusy=true; try{ gcRender(cGc, cAll); }catch(e){}
    setTimeout(function(){ gcBusy=false; },0);
  }
  /* ⛔ "לפרטים המלאים" לא מוציא מהסל: חלון מידע שנבנה מהזכאות של אותו
     מכשיר (אותו תוכן של המודאל בעמוד המוצר). אסי, 09/08. */
  var TICK='<svg viewBox="0 0 24 24"><path d="M5 12.5l4.2 4.2L19 7"/></svg>';
  var XMK ='<svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg>';
  var GC_TXT={
    gc:{ name:'Green Care', per:'הרחבת אחריות · שנה שנייה', badge:'',
      li:[[1,'שנה שנייה של אחריות מלאה — אותם תנאים של אחריות הבסיס'],
          [1,'תיקונים במעבדה שלנו · איסוף מהבית'],
          [0,'לא כולל שברים ונזקי לקוח']] },
    gcp:{ name:'Green Care <b>+</b>', per:'הגנה מלאה · 24 חודשים', badge:'הכי משתלם',
      li:[[1,'אחריות תיקונים מלאה לשנתיים'],
          [1,'עד 4 תיקוני שברים חינם (מצלמות / גב / שקע טעינה)'],
          [1,'החלפת מסך שבור — פעם אחת, בהשתתפות עצמית'],
          [1,'נזק מוחלט בשנה השנייה — מכשיר שווה־ערך או זיכוי, לבחירתכם'],
          [1,'מכשיר חלופי אם התיקון מעל שעתיים']] }
  };
  function giPlan(pid,plan,price,added){
    var t=GC_TXT[plan];
    return '<div class="gi-plan"><div class="gi-ph"><span>'+t.name+
      (t.badge?'<span class="gi-badge">'+t.badge+'</span>':'')+'</span>'+
      '<span class="gi-pp">‏₪'+(+price).toLocaleString('en-US')+'</span></div>'+
      '<div class="gi-per">'+t.per+'</div><ul>'+
      t.li.map(function(r){ return '<li'+(r[0]?'':' class="no"')+'>'+(r[0]?TICK:XMK)+'<span>'+r[1]+'</span></li>'; }).join('')+
      '</ul><button type="button" class="gi-add'+(added?' on':'')+'" data-plan="'+plan+
      '" data-pid="'+pid+'" data-price="'+price+'">'+(added?'נוסף להזמנה · להסרה':'הוספה להזמנה')+'</button></div>';
  }
  function giOpen(pid){
    var conf=(cGc||{})[pid]; if(!conf) return;
    var box=document.getElementById('gmGcInfo');
    if(!box){
      box=document.createElement('div'); box.id='gmGcInfo';
      box.innerHTML='<div class="gi-back"></div><div class="gi-box">'+
        '<div class="gi-head"><svg class="ic" viewBox="0 0 24 24">'+
        '<path d="M12 2.5 4.5 5.5v6c0 4.5 3.2 8 7.5 10 4.3-2 7.5-5.5 7.5-10v-6z"/>'+
        '<path d="M8.8 11.8l2.3 2.3 4.3-4.5"/></svg><b>Green Care</b>'+
        '<button type="button" class="gi-x" aria-label="סגור">✕</button></div>'+
        '<div class="gi-body"></div></div>';
      document.body.appendChild(box);
    }
    var added=!!document.querySelector('#cartDrawer .gcopt.added[data-pid="'+pid+'"]');
    var rows='';
    if(conf.tiers&&+conf.tiers.gc&&+conf.prices.gc>0)  rows+=giPlan(pid,'gc',conf.prices.gc,added);
    if(conf.tiers&&+conf.tiers.gcp&&+conf.prices.gcp>0) rows+=giPlan(pid,'gcp',conf.prices.gcp,added);
    box.querySelector('.gi-body').innerHTML=
      '<h4>מה כלול בהגנה?</h4><p class="gi-sub">'+esc(dec(conf.name||''))+
      ' · המסלולים המוצגים הם אלה שזמינים למכשיר הזה</p>'+rows+
      '<div class="gi-note"><b>השתתפות עצמית — שקוף מראש:</b> החלפת מסך = <b>50% ממחיר תיקון המסך</b> ביום הפנייה לפי המחירון באתר · נזק מוחלט = השתתפות עצמית קבועה למדרגת המחיר. שווי המכשיר בנזק מוחלט נקבע לפי מחירון היד־השנייה שלנו ביום הפנייה.</div>'+
      '<div class="gi-tak">יש לקרוא את <a href="/green-care-terms/" target="_blank" rel="noopener">התקנון וכתב השירות המלא</a> · אינו פוליסת ביטוח · לא כולל אובדן/גניבה</div>';
    box.classList.add('on');
  }
  function giClose(){ var b=document.getElementById('gmGcInfo'); if(b) b.classList.remove('on'); }
  var hgBusy=false;
  function hideGcDom(){
    var d=document.getElementById('cartDrawer'); if(!d||hgBusy) return 0;
    hgBusy=true;                       /* מונע כניסה חוזרת דרך המאזין */
    var gcQty=0, rest=0;
    d.querySelectorAll('.citem').forEach(function(r){
      var nm=dec((r.querySelector('.citem-nm')||{}).textContent||'');
      var q=parseInt((r.querySelector('.cqty span')||{}).textContent,10)||1;
      if(/green ?care/i.test(nm)){
        gcQty+=q;
        if(r.style.display!=='none'){ r.style.display='none'; r.setAttribute('data-gcline','1'); }
      } else { rest+=q; }
    });
    if(gcQty) setCount(rest);
    hgBusy=false;
    return gcQty;
  }
  function hideGcLines(items){ hideGcDom(); }
  function gcRender(map, items){
    hideGcLines(items);
    var addedTxt=items.filter(function(it){return /green ?care/i.test(dec(it.name||''));})
      .map(function(it){ var extra=(it.item_data||[]).map(function(m){return m.value;}).join(' ');
        return (dec(it.name||'')+' '+extra).toLowerCase(); });
    var gcUsed={};
    document.querySelectorAll('#cartDrawer .citem').forEach(function(ci){
      if(ci.getAttribute('data-gcline')) return;   /* שורת השירות עצמה (מוסתרת) */
      var nx=ci.nextElementSibling;
      var exist=(nx&&nx.classList.contains('gcopts'))?nx:null;   /* לא מוחקים לפני שיודעים */
      var key=ci.getAttribute('data-key'), pid=ci.getAttribute('data-pid');
      if(!pid){ var m=items.filter(function(it){return it.key===key;})[0]; pid=m?String(m.id):''; }
      var conf=map[pid];
      if(!conf){ if(exist){ drop(exist); } return; }
      var nm=window.gmGcShort(conf.name);
      /* סימון פר-מסלול ופר-מכשיר: כל שורת שירות "נצרכת" ע"י מכשיר אחד בלבד (אחרת שני
         מכשירים מאותו דגם + שני המסלולים סומנו "נוסף" על שורה אחת, 17/11) */
      var hit=-1;
      if(nm) for(var hi=0;hi<addedTxt.length;hi++){ if(!gcUsed[hi] && addedTxt[hi].indexOf(nm)>-1){ hit=hi; break; } }
      if(hit>-1) gcUsed[hit]=1;
      var hitTxt=hit>-1?addedTxt[hit]:'';
      var planAdded={gcp:hitTxt.indexOf('24 ח')>-1, gc:!!hitTxt && hitTxt.indexOf('24 ח')<0};
      var isAdded=gcResolve(String(conf.pid||pid), hit>-1);
      if(isAdded && hit<0){ var pp=(gcPend[String(conf.pid||pid)]||{}).plan; planAdded={gc:pp==='gc', gcp:pp!=='gc'}; }
      if(!isAdded) planAdded={gc:false,gcp:false};
      var rows='';
      if(conf.tiers&&+conf.tiers.gc&&+conf.prices.gc>0)
        rows+=gcBtn(conf.pid||pid,'gc',conf.prices.gc,'Green Care','אחריות שנה שנייה מלאה',planAdded.gc);
      /* במובייל הכרטיסיה נשברה ל-3 שורות — משפט משנה קצר יותר (אסי, 09/08) */
      var narrow=window.matchMedia('(max-width:820px)').matches;
      if(conf.tiers&&+conf.tiers.gcp&&+conf.prices.gcp>0)
        rows+=gcBtn(conf.pid||pid,'gcp',conf.prices.gcp,'Green Care <b>+</b>',
          narrow?'24 ח׳ · שברים ונזקי נוזלים':'24 חודשים, כולל שברים ונזקי נוזלים',planAdded.gcp);
      if(!rows){ if(exist){ drop(exist); } return; }
      /* ⛔ בלי ציור-מחדש מיותר: פעימות הסנכרון גרמו להבהוב של הכרטיסייה
         (אסי, 09/08). אם המסלולים והמחירים זהים — רק מעדכנים סימון. */
      var sig=pid+'|'+(conf.prices.gc||0)+'|'+(conf.prices.gcp||0);
      if(exist && exist.getAttribute('data-sig')===sig){
        exist.querySelectorAll('.gcopt').forEach(function(b){
          var want=!!planAdded[b.getAttribute('data-gc')];
          if(b.classList.contains('added')!==want) gcPaint(b,want);
        });
        return;
      }
      if(exist){ drop(exist); }
      var wrap=document.createElement('div'); wrap.className='gcopts'; wrap.setAttribute('data-sig',sig); wrap.innerHTML=rows;
      ci.insertAdjacentElement('afterend', wrap);
      var a=document.createElement('a'); a.className='gcmore'; a.href='#';   /* נפתח כחלון, בלי ניווט */
      a.innerHTML='מה כלול בכל מסלול? <u>לפרטים המלאים</u>';
      wrap.insertAdjacentElement('afterend', a);
    });
  }
  /* הסרת בלוק המסלולים + שורת "לפרטים" שאחריו */
  function drop(el){ var n=el.nextElementSibling; if(n&&n.classList.contains('gcmore')) n.remove(); el.remove(); }
  var cIds='', cAdd=null, cGc=null, cAll=[];   /* מטמון לפי הרכב הסל */
  function isGc(it){ return /green ?care/i.test(dec(it.name||'')); }
  var syncing=false;
  function sync(){
    var d=document.getElementById('cartDrawer'); if(!d||syncing) return;   /* בלי חפיפה */
    syncing=true; setTimeout(function(){ syncing=false; }, 1200);
    style(); upgrade(d); watch(); dropGhosts();   /* הרשימה עשויה להיות מוחלפת ע"י סקריפט העמוד */
    get().then(function(c){
      var all=(c&&c.items)||[];
      /* ⛔ שורת Green Care אינה "מוצר בסל": היא לא מזכה בתוספות ולא סופרת.
         בלעדי הסינון, שורה יתומה שנשארה אחרי הסרת המכשיר השאירה את הפס חי
         (אסי, 09/08: "אין מוצרים בסל אין שום סיבה שיופיע"). */
      /* בזמן ריקון: תשובה שנוצרה לפני המחיקה עדיין מחזירה פריטים —
         אין לצייר אותם מחדש (אסי, 09/08: הפס הבהב אחרי ריקון). */
      if(now()-clearedAt<4000 && all.length) return;
      cAll=all;
      var items=all.filter(function(it){ return !isGc(it); });
      var orphans=all.filter(isGc);
      if(!items.length && orphans.length){        // נשארו רק שורות שירות ⇒ מנקים
        Promise.all(orphans.map(function(o){
          return fetch(API+'/remove-item',{method:'POST',credentials:'same-origin',
            headers:{'Content-Type':'application/json','Nonce':nonce},body:JSON.stringify({key:o.key})});
        })).then(function(){ refresh(); });
      }
      var ids=items.map(function(it){return it.id;}).filter(Boolean);
      var inCart=ids.map(Number);
      if(!ids.length){ gcRender({}, all); rail([],inCart); cIds=''; cAdd=null; cGc=null; return; }
      var key=ids.slice().sort().join(',');
      if(key===cIds && cAdd){                     /* הרכב הסל לא השתנה */
        rail(cAdd,inCart); gcRender(cGc||{}, all); return;   /* all — שורת השירות היא מקור הסימון */
      }
      cIds=key; cAdd=null; cGc=null;
      skeleton();
      fetch('/wp-json/gm-addons/v1/for-cart?ids='+ids.join(','),{credentials:'same-origin'})
        .then(function(r){return r.json();}).then(function(x){ cAdd=((x&&x.items)||[]); rail(cAdd, inCart); })
        .catch(function(){ rail([],inCart); });
      window.gmGcFetch(ids).then(function(m){ cGc=m||{}; gcRender(cGc, all); }).catch(function(){});
    });
  }
  function later(ms){ clearTimeout(tmr); tmr=setTimeout(sync, ms||400); }
  /* הוספה/הסרה יכולה להסתיים בזמנים שונים (Store API + רינדור של סקריפט
     העמוד). פעימות קצרות מבטיחות שהפס יופיע/ייעלם בלי רענון עמוד. */
  function burst(){ [400,1600,3600].forEach(function(ms){ setTimeout(sync, ms); }); }
  document.addEventListener('click', function(e){
    var t=e.target;
    if(t.closest('.cart-pill,.mcart,a.card-btn,.gm-atc')) { sideOpen(false); later(60); burst(); return; }
    if(t.closest('#cartClose,.cart-overlay')) { sideOpen(false); giClose(); return; }
    if(t.closest('#gmGcInfo .gi-x') || t.closest('#gmGcInfo .gi-back')){ giClose(); return; }
    var ga=t.closest('#gmGcInfo .gi-add');
    if(ga){ e.preventDefault();                      /* מפעיל את אותו מסלול בסל */
      var real=document.querySelector('#cartDrawer .gcopt[data-pid="'+ga.getAttribute('data-pid')+
        '"][data-gc="'+ga.getAttribute('data-plan')+'"]');
      if(real) real.click();
      giClose(); return; }
    var gm=t.closest('#cartDrawer .gcmore');
    if(gm){ e.preventDefault(); e.stopPropagation();  /* ⛔ בלי ניווט מהסל */
      var blk=gm.previousElementSibling, btn=blk&&blk.querySelector('.gcopt');
      if(btn) giOpen(btn.getAttribute('data-pid'));
      return; }
    if(t.closest('#cartClear')){ e.preventDefault(); e.stopPropagation(); clearCart(); return; }
    if(t.closest('#gmSideCta')){ e.preventDefault(); sideOpen(true); return; }
    if(t.closest('#cartSideBack')){ e.preventDefault(); sideOpen(false); return; }
    if(t.closest('#cartDrawer .citem-rm') || t.closest('#cartDrawer .cqty button')){ burst(); }
    /* בחירת צבע בפס = ההוספה עצמה */
    var sw=t.closest('.asw');
    if(sw){ e.preventDefault(); e.stopPropagation();
      railAdd(sw.closest('.acard'), +sw.getAttribute('data-vid'), sw.getAttribute('data-attrs'));
      return; }
    var aa=t.closest('.aadd');
    if(aa && !aa.disabled){ e.preventDefault(); e.stopPropagation();
      var card0=aa.closest('.acard'), swbox=card0&&card0.querySelector('.acard-sw');
      if(swbox){ swbox.hidden=!swbox.hidden; card0.classList.toggle('open', !swbox.hidden); return; }
      var id=+aa.getAttribute('data-aid'); if(!id) return;
      var card=aa.closest('.acard');
      var info={ name:(card.querySelector('.acard-n')||{}).textContent||'',
                 img:(card.querySelector('img')||{}).src||'',
                 price:parseFloat(((card.querySelector('.acard-p')||{}).textContent||'').replace(/[^0-9.]/g,''))||0 };
      aa.disabled=true; aa.classList.add('done'); aa.textContent='✓';
      RAIL_ADDED[id]=1; sideCount(Object.keys(RAIL_ADDED).length);
      ghost(info); bumpSub(info.price); bumpCount(1);          /* מיידי — לפני השרת */
      add(id).then(function(){ refresh(); later(400); })
        .catch(function(){ aa.disabled=false; aa.classList.remove('done'); aa.textContent='+';
          delete RAIL_ADDED[id]; sideCount(Object.keys(RAIL_ADDED).length);
          bumpSub(-info.price); bumpCount(-1); dropGhosts(); });
      return; }
    var gc=t.closest('.gcopt');
    /* לחיצה שנייה על מסלול שכבר נוסף ⇒ הסרה מהסל (אסי, 09/08) */
    if(gc && gc.classList.contains('added')){ e.preventDefault(); e.stopPropagation();
      var pr=+gc.getAttribute('data-price')||0;
      gcPaint(gc, false); bumpSub(-pr); gcWant(gc.getAttribute('data-pid'),false);   /* מיידי */
      gcRemove(gc.getAttribute('data-pid'))
        .then(function(){ refresh(); later(400); })
        .catch(function(){ gcPaint(gc, true); bumpSub(pr); gcWant(gc.getAttribute('data-pid'),true); });
      return; }
    if(gc){ e.preventDefault(); e.stopPropagation();
      var pr=+gc.getAttribute('data-price')||0;
      gcPaint(gc, true); bumpSub(pr); gcWant(gc.getAttribute('data-pid'),true,gc.getAttribute('data-gc'));      /* מיידי */
      var fd=new FormData(); fd.append('action','gm_svc_greencare');
      fd.append('plan',gc.getAttribute('data-gc'));
      fd.append('product_id',gc.getAttribute('data-pid'));
      fd.append('price',gc.getAttribute('data-price'));
      fetch('/wp-admin/admin-ajax.php',{method:'POST',credentials:'same-origin',body:fd})
        .then(function(r){ return r.json(); })
        .then(function(j){ if(j&&j.success===false){ gcPaint(gc,false); bumpSub(-pr); gcWant(gc.getAttribute('data-pid'),false); return; }
          refresh(); later(400); })
        .catch(function(){ gcPaint(gc,false); bumpSub(-pr); gcWant(gc.getAttribute('data-pid'),false); });
      return; }
  }, true);
  document.addEventListener('keydown', function(e){ if(e.key==='Escape') giClose(); });
  function flagOpen(){
    var dr=document.getElementById('cartDrawer');
    var on=!!dr && dr.classList.contains('open');
    document.documentElement.classList.toggle('gm-cart-open', on);
    /* ⚠️ ל-Chaty יש !important משלו — כלל בגיליון שלנו לא ניצח. סגנון
       inline עם important הוא הדרך היחידה לנצח אותו (אסי, 09/08). */
    document.querySelectorAll('.chaty-widget,#chaty-widget-0').forEach(function(w){
      if(on){ w.style.setProperty('opacity','0','important');
              w.style.setProperty('pointer-events','none','important'); }
      else  { w.style.removeProperty('opacity'); w.style.removeProperty('pointer-events'); }
    });
  }
  function watch(){
    var dr=document.getElementById('cartDrawer');
    if(dr && !dr.__gmw2){ dr.__gmw2=1; flagOpen();
      /* fallback: אם סקריפט העמוד מחליף את .cart-items כולו, המשקיף הפנימי
         מתנתק — לכן משקיפים גם על המגירה עצמה (אסי, 09/08). */
      new MutationObserver(function(){ flagOpen(); hideGcDom(); dropGhosts(); gcRepaint(); later(300); })
        .observe(dr,{childList:true,subtree:true,attributes:true,attributeFilter:['class']});
    }
    var it=document.getElementById('cartItems'); if(!it||it.__gmw) return; it.__gmw=1;
    /* כל שינוי ברשימת הפריטים (הוספה/הסרה/ריקון) מפעיל סנכרון — כך שהפס
       נעלם ברגע שהסל מתרוקן, וגם מתעדכן כשמוסיפים מוצר. (אסי, 09/08) */
    new MutationObserver(function(){ hideGcDom(); dropGhosts(); gcRepaint(); later(250); }).observe(it,{childList:true,subtree:true});
  }
  function boot(){
    style(); var d=document.getElementById('cartDrawer'); if(d){ upgrade(d); watch(); }
    /* טעינה מוקדמת בזמן סרק — כשהלקוח פותח את המגירה המידע כבר כאן */
    var idle=window.requestIdleCallback||function(f){return setTimeout(f,250);};
    idle(function(){ sync(); });
  }
  if(document.readyState!=='loading') boot(); else document.addEventListener('DOMContentLoaded', boot);
  setTimeout(function(){ var d=document.getElementById('cartDrawer'); if(d){ upgrade(d); watch(); } }, 1500);
})();
