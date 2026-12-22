/* Green Mobile — עמוד המוצר החדש: גלריה, טאבים, וסנכרון תמונת-וריאציה.
   הטופס עצמו = WooCommerce המקורי (וריאציות/סל עובדים כרגיל). */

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
(function ($) {
  'use strict';

  /* גלריה: לחיצה על ממוזערת מחליפה את התמונה הראשית */
  $(document).on('click', '.gth', function () {
    var full = $(this).data('full');
    if (!full) return;
    $('.gth').removeClass('sel');
    $(this).addClass('sel');
    $('.gmain img').attr('src', full).removeAttr('srcset sizes');
  });

  /* לייטבוקס: לחיצה על התמונה הראשית מגדילה למסך מלא, עם דפדוף בין תמונות
     הגלריה (חיצים/מקלדת/לחיצה על הרקע לסגירה) */
  function gmLbImgs() {
    var list = $('.gth').map(function () { return $(this).data('full'); }).get().filter(Boolean);
    if (!list.length) { var s = $('.gmain img').attr('src'); if (s) list = [s]; }
    return list;
  }
  function gmLbShow(i) {
    var imgs = $('#gmLb').data('imgs') || []; if (!imgs.length) return;
    i = ((i % imgs.length) + imgs.length) % imgs.length;
    $('#gmLb').data('idx', i).find('.gm-lb-img').attr('src', imgs[i]);
    $('#gmLb .gm-lb-cnt').text((i + 1) + ' / ' + imgs.length);
    $('#gmLb .gm-lb-prev,#gmLb .gm-lb-next').toggle(imgs.length > 1);
    $('#gmLb .gm-lb-cnt').toggle(imgs.length > 1);
  }
  function gmLbClose() { $('#gmLb').removeClass('open'); document.body.style.overflow = ''; }
  $(document).on('click', '.gm-pdp-wrap .gmain img', function () {
    var imgs = gmLbImgs(); if (!imgs.length) return;
    if (!$('#gmLb').length) {
      $('body').append(
        '<div id="gmLb" aria-modal="true" role="dialog" aria-label="תצוגת תמונה מוגדלת">' +
        '<button type="button" class="gm-lb-x" aria-label="סגור">×</button>' +
        '<button type="button" class="gm-lb-prev" aria-label="הקודמת">‹</button>' +
        '<img class="gm-lb-img" alt="">' +
        '<button type="button" class="gm-lb-next" aria-label="הבאה">›</button>' +
        '<div class="gm-lb-cnt"></div></div>');
      $('#gmLb').on('click', function (e) { if (e.target === this || $(e.target).is('.gm-lb-x')) gmLbClose(); });
      $('#gmLb .gm-lb-prev').on('click', function () { gmLbShow(($('#gmLb').data('idx') || 0) - 1); });
      $('#gmLb .gm-lb-next').on('click', function () { gmLbShow(($('#gmLb').data('idx') || 0) + 1); });
      $(document).on('keydown', function (e) {
        if (!$('#gmLb').hasClass('open')) return;
        if (e.key === 'Escape') gmLbClose();
        else if (e.key === 'ArrowLeft') gmLbShow(($('#gmLb').data('idx') || 0) + 1);
        else if (e.key === 'ArrowRight') gmLbShow(($('#gmLb').data('idx') || 0) - 1);
      });
    }
    var cur = $('.gmain img').attr('src');
    var idx = Math.max(0, imgs.indexOf(cur));
    $('#gmLb').data('imgs', imgs).addClass('open');
    document.body.style.overflow = 'hidden';
    gmLbShow(idx);
  });

  /* טאבים: תיאור / מפרט */
  $(document).on('click', '.tabbar button', function () {
    var t = $(this).data('tab');
    $('.tabbar button').removeClass('sel');
    $(this).addClass('sel');
    $('.tabpane').removeClass('sel');
    $('#tab-' + t).addClass('sel');
  });

  /* ── גלריה לכל וריאציה ─────────────────────────────────────────────
     אחרי הסרת YITH אין תוסף שמציג גלריית-וריאציה. התבנית מזרימה את התמונות
     (מה-meta שכבר קיים) ל-#gmVarGallery, וכאן מחליפים את הממוזערות בבחירת
     צבע. אין גלריה לוריאציה → נשארים עם הגלריה הראשית. */
  var GM_VAR_GAL = (function () {
    try { return JSON.parse($('#gmVarGallery').text() || '{}'); } catch (e) { return {}; }
  })();
  /* ⚠️ למוצר בלי גלריה ראשית התבנית לא מרנדרת .gthumbs בכלל (התנאי על
     get_gallery_image_ids), ואז לא היה לאן לצייר את גלריית הווריאציה —
     בדיוק המצב של רוב מוצרי הווריאציות אצלנו. יוצרים קונטיינר במידת הצורך. */
  var $thumbsBox = $('.gthumbs');
  if (!$thumbsBox.length && $('.gm-pdp-wrap .gallery').length) {
    $thumbsBox = $('<div class="gthumbs"></div>').insertAfter($('.gm-pdp-wrap .gallery .gmain').first());
  }
  var BASE_THUMBS = $thumbsBox.length ? $thumbsBox.html() : '';

  function paintThumbs(imgs, mainSrc) {
    if (!$thumbsBox.length) return;
    var h = '<button type="button" class="gth sel" data-full="' + mainSrc + '">' +
            '<img src="' + mainSrc + '" alt=""></button>';
    imgs.forEach(function (im) {
      h += '<button type="button" class="gth" data-full="' + im.full + '">' +
           '<img src="' + im.thumb + '" alt=""></button>';
    });
    $thumbsBox.html(h).show();
  }

  /* וריאציה נבחרה → תמונת הווריאציה לגלריה הראשית + גלריית הווריאציה */
  $(document).on('found_variation', 'form.variations_form', function (e, variation) {
    if (!variation) return;
    var main = variation.image && variation.image.full_src;
    if (main) {
      $('.gmain img').attr('src', main).removeAttr('srcset sizes');
      $('.gth').removeClass('sel');
    }
    var imgs = GM_VAR_GAL[String(variation.variation_id)];
    if (imgs && imgs.length && main) {
      paintThumbs(imgs, main);
    } else if (main) {
      /* ⚠️ וריאציה בלי גלריה ייעודית: להציג את תמונת הווריאציה בלבד.
         BASE_THUMBS הוא של וריאציית ברירת-המחדל — שחזור שלו מציג ללקוח
         תמונות בצבע הלא נכון (Fold8 Ultra ירוק הראה מוקטנות של הלבן). */
      paintThumbs([], main);
    } else if (BASE_THUMBS) {
      $thumbsBox.html(BASE_THUMBS);
      $('.gth').removeClass('sel').first().addClass('sel');
    }
  });
  $(document).on('reset_data', 'form.variations_form', function () {
    if (window.GM_VSWITCH) return;   /* החלפת צירוף ברקע — לא לטעון את תמונת ברירת-המחדל באמצע */
    if (BASE_THUMBS) $thumbsBox.html(BASE_THUMBS);
    var $first = $('.gth').first();
    if ($first.length) $first.trigger('click');
  });
})(jQuery);

/* ═══ polish r2: תוויות חכמות, בחירת ברירת-מחדל, מחיר חי, אייקון בכפתור ═══ */
(function ($) {
  'use strict';
  /* ⚠️ נקרא *פעם אחת* בזמן פרסינג: תוסף הסוואצ'ים משכתב את הכתובת עם
     הפרמטרים שלו ומוחק את gmv, לפני שנתוני הוריאציות בכלל נטענו. קריאה
     מ-location.search בזמן הניסיון החוזר מחזירה ריק והקישור מתעלם בשקט. */
  var GM_DEEP_VID = (location.search.match(/[?&]gmv=(\d+)/) || [])[1] || '';
  var CART_SVG = '<svg style="width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:1.8" viewBox="0 0 24 24"><circle cx="9" cy="19.5" r="1.4"/><circle cx="17" cy="19.5" r="1.4"/><path d="M3 4h2.5l2.2 11.5h10.4L20.5 8H7"/></svg>';
  var origPrice = null;

  function labelRow($ul) {
    /* "בחירת צבע" → "צבע: <הערך הנבחר>" — הערך נקרא מה-select הקנוני של WC */
    var $row = $ul.closest('tr, .value').closest('tr');
    var $label = $row.find('label').first();
    if (!$label.length) return;
    var base = ($label.data('gmBase') || $label.text().split(':')[0].trim().replace(/^בחירת\s+/, ''));
    $label.data('gmBase', base);
    var $sel = $row.find('select').first();
    var cur = '';
    if ($sel.length && $sel.val()) cur = $sel.find('option:selected').text().trim();
    $label.html(base + (cur ? ': <span class="curval">' + cur + '</span>' : ''));
  }
  function labelAll() { $('.gm-atc .variable-items-wrapper').each(function () { labelRow($(this)); }); }

  function autoSelect() {
    /* מוצר וריאציות בלי בחירה — בוחרים אוטומטית את האופציה הראשונה הזמינה */
    $('.gm-atc .variable-items-wrapper').each(function () {
      var $ul = $(this);
      if ($ul.find('.variable-item.selected').length) return;
      /* ⚠️ ה-select הוא מקור האמת: כשמגיעים מקישור עמוק השרת כבר סימן בו את
         הערך, אבל מחלקת ה-selected על הסוואץ' עדיין לא הוחלה. בלי הבדיקה הזו
         היינו לוחצים על האופציה הראשונה ודורסים את מה שהקישור ביקש — כך
         "יבואן רשמי" בקישור ששותף הפך ל"יבואן מקביל" (הפרש ₪374). */
      var $sel = $ul.closest('tr, .value').find('select[name^="attribute_"]').first();
      if (!$sel.length) $sel = $ul.siblings('select[name^="attribute_"]').first();
      if ($sel.length && $sel.val()) return;
      var $first = $ul.find('.variable-item:not(.disabled)').first();
      if ($first.length) $first.trigger('click');
    });
  }

  /* ═══ עמוד-מוצר v2 — הוחל מהפיילוט (37256) לכל המוצרים, אסי 31/07 ═══
   * באנר חבילה מתחת לכותרת + קיפול "קרא עוד" על התיאור הקצר.
   * הבאנר **מונחה-נתונים**: תוסף gm-addons (v0.5.0+) מוציא data-banner/-m/-alt
   * על .gm-addons מתוך מטא התוספת (_gm_addon_banner) — הבאנר מופיע אוטומטית
   * בכל מוצר שמשויכת אליו חבילה עם באנר, לפי הסוג (iPhone/Samsung/...). */
  $(function () {
    /* ⚠️ esc() של הסל חי ב-IIFE אחר (הלקח מס' 6) — עותק מקומי, כולל מרכאות
     * כי הטקסט נכנס לתוך value של מאפיין. */
    function escA(s) { return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'); }
    var $ad = $('.gm-addons').first();
    var d = $ad.attr('data-banner') || '';
    var m = $ad.attr('data-banner-m') || d;
    var altTxt = $ad.attr('data-banner-alt') || 'חבילת אביזרים במחיר מיוחד';
    var $t = $('.gm-pdp-wrap .ptitle').first();
    if (d && $t.length && !$('.gm-bundle-banner').length) {
      $t.after(
        '<a class="gm-bundle-banner" aria-label="' + escA(altTxt) + '">' +
        '<picture><source media="(max-width:820px)" srcset="' + m + '">' +
        '<img src="' + d + '" alt="' + escA(altTxt) + '" width="1046" height="320"></picture></a>');
      $(document).on('click', '.gm-bundle-banner', function (e) {
        e.preventDefault();
        var ad = document.querySelector('.gm-addons');
        if (ad) { ad.scrollIntoView({ behavior: 'smooth', block: 'center' });
          var chip = ad.querySelector('.gm-ad-chip'); if (chip && !chip.classList.contains('on')) chip.click(); }
      });
    }
    /* קיפול התיאור הקצר — הטקסט נשאר ב-DOM במלואו (SEO) */
    var $ps = $('#gmPshort');
    var clampIfLong = function () {
      if (!$ps.length || $ps.find('.gm-readmore').length) return;
      if ($ps[0].scrollHeight < 60) return;          /* קצר ממילא — אין מה לקפל */
      $ps.addClass('gm-clamp');
      var $btn = $('<button type="button" class="gm-readmore">קרא עוד ▾</button>');
      $ps.after($btn);
      $btn.on('click', function () {
        var open = $ps.hasClass('gm-clamp');
        $ps.toggleClass('gm-clamp', !open);
        $btn.text(open ? 'הצג פחות ▴' : 'קרא עוד ▾');
      });
    };
    /* התוכן מוזרק ע"י ה-JS אחרי טעינה — מנסים כמה פעמים.
     * (.pinfo מוסתרת ב-CSS — שורות השירות שבה כבר מוצגות בקוביות האמון.) */
    var tries = 0, iv = setInterval(function () {
      if ($ps.text().trim()) { clampIfLong(); clearInterval(iv); }
      else if (++tries > 20) clearInterval(iv);
    }, 250);
  });

  /* עוטף דביק לגלריה — ראה ההערה ב-gm-product.css (.gallery>.gsticky).
   * נעשה ב-JS ולא בתבנית כדי שלא יידרש עדכון תוסף; ⚠️ אם התבנית תעטוף בעצמה,
   * התנאי כאן מונע עטיפה כפולה. */
  $(function () {
    var $g = $('.gm-pdp-wrap .gallery').first();
    if ($g.length && !$g.children('.gsticky').length) $g.children().wrapAll('<div class="gsticky"></div>');
  });

  $(function () {
    var $btn = $('.gm-atc .single_add_to_cart_button');
    if ($btn.length && !$btn.find('svg').length) $btn.prepend(CART_SVG + ' ');
    $('.gm-atc form.cart').not('.variations_form').addClass('gm-simple');
    origPrice = $('.pricebox').html();
    labelAll();
    /* קישור עמוק (gmv) גובר על הבחירה האוטומטית. ⚠️ נתוני הוריאציות נטענים
       מאוחר ובזמן משתנה לפי כובד העמוד, ולכן מנסים שוב עד שהוריאציה בפועל
       היא המבוקשת — ניסיון בודד בתזמון קבוע נכשל בשקט. */
    if (GM_DEEP_VID) gmDeepLinkRetry();
    else setTimeout(autoSelect, 350);
  });

  $(document).on('click', '.gm-atc .variable-item', function () { setTimeout(labelAll, 60); });
  function gmEnsureSku() {
    var $s = $('#gmSku');
    if (!$s.length) {                       /* התבנית לא הועלתה — מזריקים לבד לפני הטאבים */
      var $tabs = $('.tabs').first(); if (!$tabs.length) return null;
      $s = $('<div id="gmSku" class="gm-sku" style="display:none">מק״ט: <span class="gm-sku-v"></span></div>');
      $tabs.before($s);
    }
    return $s;
  }
  function gmSetSku(sku) {
    var $s = gmEnsureSku(); if (!$s) return;
    if (sku) { $s.find('.gm-sku-v').text(sku); $s.show(); } else { $s.hide(); }
  }
  function gmParentSku() { var $s = $('#gmSku'); return $s.length ? ($s.attr('data-parent-sku') || '') : ''; }
  /* ── שיתוף: קישור מקוצר לתצורה שנבחרה ──
     תוסף הסוואצ'ים כבר כותב את התצורה לכתובת, אבל שם תכונה בעברית + ערך
     נשמרים מקודדי-URL והקישור יוצא ~256 תווים. המקצר (/s/XXXXXX) הופך אותו
     ל-34, וזה המקרה השכיח ביותר: לקוח שואל על צבע ונפח מסוימים. */
  var GM_LINK_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/>' +
                    '<path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/></svg>';
  function gmCopyText(txt, btn) {
    var $t = $(btn).find('span');
    var done = function () { $(btn).addClass('done'); $t.text('הקישור הועתק ✓'); };
    /* אם ההעתקה נחסמה — מציגים את הקישור עצמו, שתמיד תהיה דרך לקבל אותו */
    var fallback = function () { $(btn).addClass('done'); $t.text(txt.replace(/^https?:\/\//, '')); btn.title = txt; };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(txt).then(done).catch(fallback); return;
    }
    var ta = document.createElement('textarea'); ta.value = txt; document.body.appendChild(ta); ta.select();
    var ok = false; try { ok = document.execCommand('copy'); } catch (e) {}
    document.body.removeChild(ta); ok ? done() : fallback();
  }
  /* ⚠️ קידוד כפול כאן הוא *נכון*, לא באג: הטקסונומיה והערך של תכונה עברית
     נשמרים ב-WP כשהם עצמם מקודדים (pa_%d7%90…), ולכן כדי ש-PHP יקבל את
     המחרוזת הזו צריך שכבת קידוד נוספת (%25d7%2590…). אומת חי מול וריאציה
     45613: בקידוד יחיד התכונה נופלת לברירת המחדל והמחיר שגוי ב-₪750.
     בונים מהטופס ולא מ-location.href כדי לא להיות תלויים במה שתוסף
     הסוואצ'ים הספיק לכתוב לכתובת. */
  function gmVariationUrl() {
    var base = location.origin + location.pathname;
    var parts = [];
    $('form.variations_form select[name^="attribute_"]').each(function () {
      if (!this.value) return;
      parts.push(encodeURIComponent(this.name) + '=' + encodeURIComponent(this.value));
    });
    /* ⚠️ מזהה הוריאציה הוא העוגן האמיתי. אומת מול השרת: כשטקסונומיית התכונה
       היא עברית (pa_%d7%90…) WooCommerce *לא* מסמן אותה מפרמטרי הכתובת בשום
       קידוד — sanitize_title מסלק את סימני ה-% ולכן שם הפרמטר לעולם לא תואם.
       פרמטרי ה-attribute נשארים לתאימות/SEO, ו-gmv הוא מה שמבטיח דיוק. */
    var vid = $('form.variations_form input.variation_id').val();
    if (vid) parts.push('gmv=' + vid);
    return parts.length ? base + '?' + parts.join('&') : base;
  }
  /* החלת קישור עמוק לפי gmv — לוחצים על הסוואצ'ים של הוריאציה כדי שגם הממשק
     וגם ה-select יתעדכנו, ולא רק המחיר. */
  function gmApplyDeepLink() {
    var m = GM_DEEP_VID ? [null, GM_DEEP_VID] : null;
    if (!m) return false;
    var $f = $('form.variations_form').first();
    if (!$f.length) return false;
    var list = $f.data('product_variations');
    if (!list || !list.length) return false;
    var v = null;
    for (var i = 0; i < list.length; i++) {
      if (String(list[i].variation_id) === m[1]) { v = list[i]; break; }
    }
    if (!v || !v.attributes) return false;
    Object.keys(v.attributes).forEach(function (k) {
      var val = v.attributes[k];
      if (!val) return;
      var $s = $f.find('select').filter(function () { return this.name === k; });
      /* ⚠️ לחיצה על סוואץ' שכבר נבחר *מבטלת* אותו — בלי הבדיקה הזו החלת
         הקישור הייתה מרוקנת את הבחירה והמחיר חוזר לטווח. */
      if ($s.length && $s.val() === val) return;
      var $ul = $f.find('ul.variable-items-wrapper[data-attribute_name="' + k + '"]');
      var $li = $ul.find('li.variable-item').filter(function () {
        return $(this).attr('data-value') === val;
      });
      if ($li.length) { $li.trigger('click'); return; }
      if ($s.length) $s.val(val).trigger('change');
    });
    $f.trigger('check_variations');
    return true;
  }
  /* ניסיון חוזר עד שהוריאציה בפועל היא המבוקשת (או עד תקרת ניסיונות) */
  function gmDeepLinkRetry() {
    if (!GM_DEEP_VID) return;
    var tries = 0;
    (function attempt() {
      tries++;
      gmApplyDeepLink();
      if ($('form.variations_form input.variation_id').val() === GM_DEEP_VID || tries >= 14) return;
      setTimeout(attempt, 400);
    })();
  }
  function gmMountShare() {
    if (document.getElementById('gmShare')) return;
    var anchor = document.getElementById('gmSku') || document.querySelector('.gm-atc');
    if (!anchor || !anchor.parentNode) return;
    var b = document.createElement('button');
    b.type = 'button'; b.className = 'gm-share'; b.id = 'gmShare';
    b.title = 'העתקת קישור למוצר'; b.setAttribute('aria-label', 'העתקת קישור למוצר');
    b.innerHTML = GM_LINK_SVG + '<span></span>';
    b.addEventListener('click', function () {
      $(b).removeClass('done').find('span').text('');
      var url = gmVariationUrl();
      fetch('/wp-json/gm-short/v1/make', { method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ url: url }) })
        .then(function (r) { return r.ok ? r.json() : Promise.reject(); })
        .then(function (d) { gmCopyText(d.short || url, b); })
        .catch(function () { gmCopyText(url, b); });   /* נפילה לכתובת המלאה */
    });
    /* שורה אחת: מק"ט + אייקון קטן לצידו. עוטפים בשורה כדי שהאייקון יישאר
       גלוי גם כשאין מק"ט (שורת המק"ט מוסתרת במקרה כזה). */
    var row = document.createElement('div');
    row.className = 'gm-metarow';
    anchor.parentNode.insertBefore(row, anchor);
    row.appendChild(anchor);
    row.appendChild(b);
  }
  /* הכפתור מאפס את עצמו בכל החלפת תצורה — אחרת "הועתק ✓" נשאר מוצג
     בזמן שהקישור בלוח כבר מצביע על וריאציה אחרת. */
  $(document).on('found_variation reset_data', 'form.variations_form', function () {
    var $b = $('#gmShare');
    if ($b.length) $b.removeClass('done').attr('title', 'העתקת קישור למוצר').find('span').text('');
  });
  /* באדג'ים בעמוד המוצר (החליף את סניפט #42987): לפי product_tag + "יבואן רשמי"
     לפי id. נטענים מ-Store API (שמחזיר tags) ומוזרקים כאוברליי על התמונה הראשית.
     ⚠️ מקביל ל-build_category_data.py::_badges — לשמור מסונכרן. */
  var GM_TAG_BADGES = { 3513: ['preorder', 'מכירה מוקדמת'], 3515: ['instock', 'זמין במלאי'], 3514: ['gifts', 'מתנה ברכישה'] };
  var GM_IMPORTER_IDS = [43268];
  function gmRenderBadges(d) {
    try {
      var $main = $('.gm-pdp-wrap .gmain'); if (!$main.length || !d) return;
      var out = [];
      (d.tags || []).forEach(function (t) {
        if (GM_TAG_BADGES[t.id]) out.push(GM_TAG_BADGES[t.id]);
        if (t.id === 3513) {                                           /* מכירה מוקדמת */
          window.GM_PRE = window.GM_PRE || { isPre: false, date: '' };
          window.GM_PRE.isPre = true;
          if (window.gmApplyPreorder) window.gmApplyPreorder();
        }
      });
      if (GM_IMPORTER_IDS.indexOf(d.id) !== -1) out.push(['importer', 'יבואן רשמי']);
      $main.find('.gm-pdp-badges').remove();
      if (!out.length) return;
      var h = '<div class="gm-pdp-badges">' + out.map(function (b) {
        return '<span class="badge ' + b[0] + '">' + b[1] + '</span>';
      }).join('') + '</div>';
      $main.append(h);
    } catch (e) {}
  }
  $(function () {
    var m = (document.body.className.match(/postid-(\d+)/) || [])[1];
    if (!m) return;
    var $s = $('#gmSku');
    var parent = $s.length ? ($s.attr('data-parent-sku') || null) : null;
    if (parent) gmSetSku(parent);                       /* התבנית סיפקה מק"ט אב */
    gmMountShare();
    fetch('/wp-json/wc/store/v1/products/' + m, { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!parent) {
          var $e = gmEnsureSku(); if ($e) $e.attr('data-parent-sku', d.sku || '');
          /* ⚠️ לא לדרוס מק"ט שכבר הוצג מהוריאציה: התשובה כאן אסינכרונית ומגיעה
             *אחרי* found_variation, ובמוצר משתנה ה-sku של האב לרוב ריק — מה
             שגרם למק"ט להופיע לכמה שניות ואז להיעלם. */
          if (!$('#gmSku .gm-sku-v').text().trim()) gmSetSku(d.sku || '');
        }
        gmRenderBadges(d);
      })
      .catch(function () {});
  });
  /* ── מונה צפיות (ביקון עמיד-מטמון): נורה מהלקוח פעם אחת לכל מוצר בסשן.
     LiteSpeed/Cloudflare מגישים HTML ממטמון בלי PHP, אז ספירה בצד-שרת ברינדור
     אינה אמינה — הביקון מבטיח ספירה בכל טעינה אמיתית של דפדפן. הצד השני:
     gm-product/v1/view בתוסף greenmobile-product (סינון בוטים + דה-דופ IP). ── */
  $(function () {
    try {
      var pid = (document.body.className.match(/postid-(\d+)/) || [])[1];
      if (!pid || navigator.webdriver) return;
      var k = 'gmv-' + pid;
      if (sessionStorage.getItem(k)) return;
      sessionStorage.setItem(k, '1');
      var fire = function () {
        fetch('/wp-json/gm-product/v1/view', {
          method: 'POST', credentials: 'same-origin', keepalive: true,
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: +pid })
        }).catch(function () {});
      };
      if ('requestIdleCallback' in window) requestIdleCallback(fire, { timeout: 3000 });
      else setTimeout(fire, 1500);
    } catch (e) {}
  });
  $(document).on('found_variation', 'form.variations_form', function (e, variation) {
    labelAll();
    if (variation && variation.price_html) $('.pricebox').html(variation.price_html);
    gmSetSku(variation && variation.sku ? variation.sku : gmParentSku());  /* מק"ט הווריאציה */
  });
  $(document).on('reset_data', 'form.variations_form', function () {
    if (window.GM_VSWITCH) return;   /* החלפת צירוף ברקע — found_variation יצייר את המחיר הסופי */
    labelAll();
    if (origPrice) $('.pricebox').html(origPrice);
    /* reset_data נורה גם באתחול הסוואצ'ים, לפני found_variation — לא לאפס
       את המק"ט כשוריאציה בפועל נבחרת. */
    if (!$(this).find('input.variation_id').val()) gmSetSku(gmParentSku());
  });
})(jQuery);

/* ═══ polish r3: תווית נקייה, אייקוני אמון, מיקום המקושרים, מודאלי שירות ═══ */
(function ($) {
  'use strict';

  /* תווית "צבע: חום" — בסיס נקי גם אם התוסף/ריצה קודמת הוסיפו ערך */
  function cleanBase(t) { return t.split(':')[0].trim().replace(/^בחירת\s+/, ''); }
  var origLabelRow = null;
  $(function () {
    $('.gm-atc table.variations label').each(function () {
      $(this).data('gmBase', cleanBase($(this).text()));
    });
  });

  /* אייקוני קו לקוביות האמון (לפי סדר: משלוח/איסוף/מעבדה/אחריות) */
  var T_ICONS = [
    '<path d="M3 7h11v8H3zM14 10h4l3 3v2h-7z"/><circle cx="7" cy="17.5" r="1.6"/><circle cx="17" cy="17.5" r="1.6"/>',
    '<path d="M4 9l8-5 8 5v10a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1z"/><path d="M9 20v-6h6v6"/>',
    '<path d="M14.7 6.3a4.5 4.5 0 0 0-6 6L3 18l3 3 5.7-5.7a4.5 4.5 0 0 0 6-6L14 13l-3-3z"/>',
    '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="M9 12l2 2 4-4"/>'
  ];
  $(function () {
    $('.trust').each(function () {
      $(this).find('.titem').each(function (i) {
        var $t = $(this);
        if ($t.find('.t-ic').length) return;
        var inner = $t.html();
        $t.html('<span class="t-ic"><svg viewBox="0 0 24 24">' + T_ICONS[i % 4] + '</svg></span><span class="t-tx">' + inner + '</span>');
      });
    });
  });

  /* הווידג'ט המקורי של המקושרים (עם הפופ-אפ) — עולה למיקום המוקאפ: לפני שורת הקנייה */
  function placeLinked() {
    /* סדר המוקאפ: צבע → נפח → אפשרויות נוספות → כמות+הוספה לסל → וידג'טים */
    var $lp = $('.gm-lp-wrap').first();
    if ($lp.length && !$lp.data('gmPlaced')) {
      var $vars = $('.gm-atc table.variations');
      if ($vars.length) { $vars.after($lp); $lp.data('gmPlaced', 1); }
      else if ($('.gm-atc').length) { $('.gm-atc form.cart').prepend($lp); $lp.data('gmPlaced', 1); }
    }
    var $svc = $('.gm-svc-addons').first();
    if ($svc.length && !$svc.data('gmPlaced') && $('.gm-atc').length) {
      $('.gm-atc').after($svc); $svc.data('gmPlaced', 1);
    }
    /* מוצר פשוט (בלי וריאציות) + בלי וידג'טי Green Care/טרייד-אין → העמודה
       השמאלית ריקה: מעבירים את קוביות האמון שמאלה (class על body ל-CSS) */
    var sparse = $('.gm-atc table.variations').length === 0 && $('.gm-svc-addons .addon').length === 0;
    $('body').toggleClass('gm-trust-left', sparse);
  }
  $(placeLinked);
  setInterval(placeLinked, 900);

  /* מודאלי Green Care / טרייד-אין — החוויה המלאה בפופ-אפ (בלי לעזוב את העמוד) */
  var SVC = {
    gc: 'https://gm-transfers.onrender.com/static/mockups/gm-greencare-landing.html',
    ti: 'https://gm-transfers.onrender.com/static/mockups/gm-tradein-mockup.html'
  };
  function svcOpen(kind) {
    var $b = $('#gmSvcBackdrop');
    if (!$b.length) {
      $b = $('<div class="gm-svc-backdrop" id="gmSvcBackdrop"><div class="gm-svc-modal">' +
             '<button type="button" class="gm-svc-x" onclick="jQuery(\'#gmSvcBackdrop\').removeClass(\'open\');document.body.style.overflow=\'\'">×</button>' +
             '<iframe id="gmSvcFrame" src="about:blank"></iframe></div></div>');
      $('body').append($b);
      $b.on('click', function (e) { if (e.target === this) { $b.removeClass('open'); document.body.style.overflow = ''; } });
    }
    $('#gmSvcFrame').attr('src', SVC[kind]);
    $b.addClass('open');
    document.body.style.overflow = 'hidden';
  }
  $(function () {
    $('.pwidgets .pw-card').each(function (i) {
      var $c = $(this), gc = $c.hasClass('gc');
      /* עיגול אייקון + וורדמארק כמו במוקאפ */
      if (!$c.find('.pw-ic').length) {
        var ic = gc
          ? '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>'
          : '<path d="M7 4 3.5 7.5 7 11"/><path d="M3.5 7.5H17a3.5 3.5 0 0 1 3.5 3.5"/><path d="M17 20l3.5-3.5L17 13"/><path d="M20.5 16.5H7A3.5 3.5 0 0 1 3.5 13"/>';
        $c.prepend('<span class="pw-ic"><svg viewBox="0 0 24 24">' + ic + '</svg></span>');
      }
      if (gc && !$c.find('.gc-word').length) {
        $c.prepend('<span class="gc-word"><span class="g1">green</span>care<b>.</b></span>');
      }
      /* לחיצה פותחת פופ-אפ במקום ניווט */
      $c.find('.pw-btn').attr('href', 'javascript:void(0)').off('click').on('click', function (e) {
        e.preventDefault();
        svcOpen(gc ? 'gc' : 'ti');
      });
    });
  });
})(jQuery);

/* ═══ r4 — פורט 1:1 של טכנולוגיית המוקאפ ═══
   מקור האמת: agents/homepage/design/generate_product_mockup.py + fetch_product.py */
(function ($) {
  'use strict';

  /* ---------- מטריצת וריאציות דלילה: cfg|color → {price, stock} ---------- */
  var M = { price: {}, avail: {}, eta: {}, colors: [], cfgs: [], colorAttr: null, cfgAttrs: [] };
  function buildMatrix() {
    var $form = $('form.variations_form');
    if (!$form.length) return false;
    var vars = $form.data('product_variations');
    if (!vars || !vars.length) return false;
    var attrNames = Object.keys(vars[0].attributes || {});
    M.colorAttr = attrNames.find(function (n) { return /color|צבע/i.test(n); }) || null;
    M.cfgAttrs = attrNames.filter(function (n) { return n !== M.colorAttr; });
    vars.forEach(function (v) {
      var color = M.colorAttr ? (v.attributes[M.colorAttr] || '') : 'יחיד';
      var cfg = M.cfgAttrs.map(function (n) { return v.attributes[n] || ''; }).join('|') || 'יחיד';
      var key = cfg + '||' + color;
      M.price[key] = v.display_price;
      M.avail[key] = v.is_in_stock ? 'in' : 'out';
      /* הזמנה מוקדמת לוריאציה: backorder ב-WC (is_in_stock=true!) + סמן
         <span class="gm-eta" data-eta="15.10.26"> בתיאור הוריאציה. בלי זה
         צבע שעוד לא הגיע מוצג "✓ במלאי · מוכן למשלוח". */
      if (/available-on-backorder/.test(v.availability_html || '')) {
        var em = /data-eta="([^"]+)"/.exec(v.variation_description || '');
        M.eta[key] = em ? em[1] : '';
        M.avail[key] = 'eta';
      }
      if (M.colors.indexOf(color) < 0) M.colors.push(color);
      if (M.cfgs.indexOf(cfg) < 0) M.cfgs.push(cfg);
    });
    return true;
  }
  function curVal(attr) {
    var $ul = $('.gm-atc .variable-items-wrapper[data-attribute_name="' + attr + '"]');
    return $ul.find('.variable-item.selected').attr('data-value') || '';
  }
  function curColor() { return M.colorAttr ? curVal(M.colorAttr) : 'יחיד'; }
  function curCfg() {
    return M.cfgAttrs.map(function (n) { return curVal(n); }).join('|') || 'יחיד';
  }
  function itemUL(attr) { return $('.gm-atc .variable-items-wrapper[data-attribute_name="' + attr + '"]'); }

  /* ---------- הבורר החכם (refresh/pickStor מהמוקאפ) ---------- */
  function refreshSmart() {
    if (!M.cfgs.length) return;
    var color = curColor();
    /* אפרוּר תצורות שלא קיימות בצבע הנבחר (מטריצה דלילה) */
    M.cfgAttrs.forEach(function (attr, ai) {
      itemUL(attr).find('.variable-item').each(function () {
        var val = $(this).attr('data-value');
        var exists = M.cfgs.some(function (cfg) {
          var parts = cfg.split('|');
          return parts[ai] === val && ((cfg + '||' + color) in M.price);
        });
        $(this).toggleClass('gm-off', !exists);
      });
    });
    /* מלאי + טקסט לפי הצירוף שנבחר */
    var key = curCfg() + '||' + color;
    if (key in M.avail) {
      var ok = M.avail[key] !== 'out';
      var $ins = $('.instk');
      var eta = M.avail[key] === 'eta';
      if ($ins.hasClass('gm-pre')) { /* מכירה מוקדמת — לא נדרסת ע"י מצב המלאי */ }
      else if (eta) $ins.removeClass('oos').addClass('gm-eta')
        .html('הזמנה מוקדמת · צפי כניסה למלאי ' + (M.eta[key] ? 'החל מ-' + esc(M.eta[key]) : 'בקרוב'));
      else if (ok) $ins.removeClass('oos gm-eta').html('✓ במלאי · מוכן למשלוח');
      else $ins.removeClass('gm-eta').addClass('oos').html('אזל מהמלאי · זמין בהזמנה מהספק');
      etaCube(eta ? (M.eta[key] || '') : null);
    }
  }
  /* קוביית "משלוח באותו היום" (השנייה) לא נכונה לצבע שעוד לא הגיע — מחליפים
     אותה בצפי הכניסה למלאי, ומחזירים את המקור כשעוברים לצבע שבמלאי.
     eta: null=להחזיר, ''=בלי תאריך, אחרת התאריך. */
  function etaCube(eta) {
    $('.trust').each(function () {
      var $c = $(this).find('.titem').eq(1);
      if (!$c.length) return;
      var $tx = $c.find('.t-tx'), $t = $tx.length ? $tx : $c;
      if (eta !== null) {
        if (!$c.hasClass('gm-eta-cube')) $c.data('gmEtaOrig', $t.html()).addClass('gm-eta-cube');
        $t.html('<b>צפי כניסה למלאי</b><span>' + (eta ? 'החל מ-' + esc(eta) : 'בקרוב') +
                ' · אפשר להזמין כבר עכשיו</span>');
      } else if ($c.hasClass('gm-eta-cube')) {
        $t.html($c.data('gmEtaOrig') || ''); $c.removeClass('gm-eta-cube');
      }
    });
  }
  /* בחירת ברירת-מחדל חכמה בטעינה: אם הצירוף שנבחר אוטומטית אזל מהמלאי —
     קופצים לצירוף שיש במלאי (מעדיפים לשמור את הצבע הנוכחי; אחרת מחליפים צבע) */
  function pickInStockDefault() {
    if (!M.cfgs.length || !Object.keys(M.avail).length) return;
    var color = curColor(), key = curCfg() + '||' + color;
    if ((key in M.avail) && M.avail[key] !== 'out') return;   /* כבר במלאי — לא נוגעים */
    var anyIn = Object.keys(M.avail).some(function (k) { return M.avail[k] !== 'out'; });
    if (!anyIn) return;                                        /* הכל אזל — משאירים כמו שהוא */
    /* 1) אותו צבע, תצורה אחרת במלאי */
    var target = null;
    M.cfgs.forEach(function (cfg) {
      if (!target && M.avail[cfg + '||' + color] === 'in') target = cfg + '||' + color;
    });
    /* 2) אחרת — הצירוף הראשון במלאי (כל צבע) */
    if (!target) {
      Object.keys(M.avail).forEach(function (k) { if (!target && M.avail[k] === 'in') target = k; });
    }
    /* 3) אין כלום במלאי — צירוף בהזמנה מוקדמת (צפי) עדיף על צירוף שאזל */
    if (!target) {
      M.cfgs.forEach(function (cfg) {
        if (!target && M.avail[cfg + '||' + color] === 'eta') target = cfg + '||' + color;
      });
      Object.keys(M.avail).forEach(function (k) { if (!target && M.avail[k] === 'eta') target = k; });
    }
    if (!target) return;
    var parts = target.split('||'), tCfg = parts[0], tColor = parts[1];
    function selCfg() {
      tCfg.split('|').forEach(function (val, ai) {
        if (!val || val === 'יחיד') return;
        itemUL(M.cfgAttrs[ai]).find('.variable-item[data-value="' + val + '"]')
          .removeClass('gm-off').trigger('click');
      });
      setTimeout(refreshSmart, 120);
    }
    if (M.colorAttr && tColor !== 'יחיד' && tColor !== color) {
      itemUL(M.colorAttr).find('.variable-item[data-value="' + tColor + '"]').trigger('click');
      setTimeout(selCfg, 150);                                /* קודם צבע, ואז תצורה */
    } else {
      selCfg();
    }
  }
  /* ⚠️ הקפיצה החכמה עברה ל-gmSmartCombo למטה (מאזין capture) — הוא מיירט
     *כל* לחיצה על ערך, לא רק על ערך מאופר, ולכן חייב לרוץ לפני תוסף
     הסוואצ'ים. אל תחזיר כאן מאזין click על .variable-item: הוא לא ייקרא. */
  $(document).on('click', '.gm-atc .variable-item', function () { setTimeout(refreshSmart, 120); });
  $(document).on('found_variation reset_data', 'form.variations_form', function () { setTimeout(refreshSmart, 60); });

  /* ---------- פרסר המפרט (פורט מדויק של הפרסר בפייתון) ---------- */
  var SPEC_LABELS = ["גודל מסך", "עמיד למים", "רזולוציה", "PPI", "צפיפות", "מעבד", "זיכרון RAM",
    "נפח אחסון", "מאפיינים נוספים", "חיישן ביומטרי", "חיישנים", "מימדים", "מידות",
    "מצלמה קדמית", "מצלמה אחורית", "מצלמה ראשית", "מצלמות", "משקל", "פלט שמע",
    "סים", "קיבולת סוללה", "סוללה", "טעינה", "מערכת הפעלה", "ערכת שבבים", "מאיץ גרפי",
    "חיבור USB", "בלוטות", "תדרי", "צבע", "מסך", "דגם"];
  function isLabel(s) {
    s = s.replace(/^\*+/, '').trim();
    return s.length <= 32 && SPEC_LABELS.some(function (k) { return s.indexOf(k) > -1; });
  }
  /* פורמט "סעיפים + תבליטים" (כותרת סעיף, שורות • , מפרידי ⸻) — למשל OnePlus 15 (37559).
     עד 09/12/2026 נפל למצב "נקודתיים" ונשבר: כותרות סעיף נדבקו לשורה הקודמת, "• רזולוציה" הפך
     לכותרת, ו-⸻ הוצג כ"———". כאן: כותרת סעיף=שורה קצרה בלי תבליט; כל תבליט בשורה משלו. */
  var SEP_RE = /^[\u2E3B\u2014\u2013_\-=~\s]+$/;
  var BUL_RE = /^[\u2022\u25CF\u25AA\u25E6\u00B7]/;
  function parseBulletSpec(lines) {
    var rows = [], cur = null;
    lines.forEach(function (l) {
      if (SEP_RE.test(l)) return;
      if (BUL_RE.test(l)) {
        var item = l.replace(BUL_RE, '').replace(/[\u200e\u200f]/g, '').trim();
        if (!item) return;
        if (!cur) { cur = ['פרטים', [], 1]; rows.push(cur); }
        cur[1].push(item);
        return;
      }
      var t = l.replace(/^\*+\s*/, '').replace(/[\u200e\u200f]/g, '').trim(), i = t.indexOf(':');
      if (i > -1 && i < t.length - 1 && i <= 40) {           /* "מפתח: ערך" בודד → שורה משלו */
        rows.push([t.slice(0, i).trim(), [t.slice(i + 1).trim()], 1]); cur = null; return;
      }
      if (t.length <= 40) { cur = [t.replace(/:\s*$/, '').trim(), [], 1]; rows.push(cur); return; }
      if (!cur) { cur = ['פרטים', [], 1]; rows.push(cur); }
      cur[1].push(t);                                      /* שורה ארוכה (רשימת מצבים וכו') */
    });
    return rows.filter(function (r) { return r[1].length; });
  }
  function parseSpec(text) {
    var lines = text.split('\n').map(function (x) { return x.trim(); }).filter(Boolean);
    var colon = lines.filter(function (l) { return l.indexOf(':') > -1; }).length;
    var bullets = lines.filter(function (l) { return BUL_RE.test(l); }).length;
    var rows = [];
    if (lines.length && bullets >= lines.length * 0.3) return parseBulletSpec(lines);
    if (lines.length && colon >= lines.length * 0.5) {
      lines.forEach(function (l) {
        var i = l.indexOf(':');
        if (i > -1) {
          var k = l.slice(0, i).replace(/[*–-\s]+$/,'').replace(/^[*–-\s]+/,'').trim();
          var v = l.slice(i + 1).trim();
          if (k && v && k.length <= 40) rows.push([k, [v]]);
          else if (v && rows.length) rows[rows.length - 1][1].push(v);
        } else if (rows.length) rows[rows.length - 1][1].push(l);
      });
    } else {
      lines.forEach(function (l) {
        if (isLabel(l)) rows.push([l.replace(/^\*+/, '').trim(), []]);
        else if (rows.length) rows[rows.length - 1][1].push(l);
      });
    }
    return rows.filter(function (r) { return r[1].length; });
  }
  function esc(s) { return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
  /* ⚠️ Store API מחזיר שמות **מקודדי-ישויות** (&#8211; במקום מקף) — esc() לבדו
   * מקפיא את הישות כטקסט ("ג'יבריש" בסל, אסי 31/07). קודם מפענחים, ואז esc. */
  function dec(s) { var t = document.createElement('textarea'); t.innerHTML = String(s == null ? '' : s); return t.value; }
  function buildSpec() {
    var $tbl = $('#tab-spec .spectbl');
    if (!$tbl.length || $tbl.data('gmParsed')) return;
    var raw = '';
    $tbl.find('tr').each(function () {
      var k = $(this).find('th').text().trim();
      if (k.indexOf('מפרט') > -1) raw = $(this).find('td').text();
    });
    if (!raw.trim()) return;
    var rows = parseSpec(raw);
    if (rows.length < 3) return;   /* פורמט לא מזוהה — משאירים את הטבלה */
    /* שורות תכונה גנריות שימושיות (בלי צירי וריאציה ובלי בלוב המפרט) */
    var extra = '';
    $tbl.find('tr').each(function () {
      var k = $(this).find('th').text().trim(), v = $(this).find('td').text().trim();
      if (!k || k.indexOf('מפרט') > -1 || k.indexOf('בחירת') > -1) return;
      if (rows.some(function (r) { return r[0] === k; })) return;
      extra += '<div class="spec-row"><div class="spec-k">' + esc(k) + '</div><div class="spec-v">' + esc(v) + '</div></div>';
    });
    var h = rows.map(function (r) {
      return '<div class="spec-row"><div class="spec-k">' + esc(r[0]) + '</div><div class="spec-v">' + (r[2] ? r[1].map(esc).join('<br>') : esc(r[1].join(' · '))) + '</div></div>';
    }).join('') + extra;
    $tbl.replaceWith('<div class="specwrap">' + h + '</div>');
  }

  /* ---------- חילוץ התיאור הקצר: פסקת שיווק + אחריות לקוביות (כמו fetch_product) ---------- */
  /* רוחב מינימלי לבאנר מתנה — מפריד בין באנר אמיתי (700+) לאייקוני קישוט (72) */
  var GIFT_MIN_W = 400;
  /* מכירה מוקדמת: נקבע מתגית 3513 ו/או משורת "אספקה החל מ-…" בתיאור הקצר.
     ⚠️ משותף בין ה-IIFE הזה לבין gmRenderBadges שב-IIFE אחר — לכן על window
     ולא משתנה מקומי (אחרת ReferenceError שנבלע ב-try/catch של הבאדג'ים). */
  var GM_PRE = window.GM_PRE = window.GM_PRE || { isPre: false, date: '' };
  /* במוצר במכירה מוקדמת "במלאי · מוכן למשלוח" הוא הבטחה שגויה — המוצר עוד לא
     יצא. מחליפים בשורת מכירה מוקדמת עם תאריך האספקה שפורסם. */
  function applyPreorder() {
    if (!GM_PRE.isPre && !GM_PRE.date) return;
    var $i = $('.instk');
    if (!$i.length) return;
    var ico = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" ' +
      'stroke-linecap="round" stroke-linejoin="round" width="15" height="15" aria-hidden="true" ' +
      'style="vertical-align:-2px;margin-inline-end:6px"><rect x="3" y="5" width="18" height="16" rx="2"/>' +
      '<line x1="3" y1="10" x2="21" y2="10"/><line x1="8" y1="3" x2="8" y2="7"/>' +
      '<line x1="16" y1="3" x2="16" y2="7"/></svg>';
    $i.removeClass('oos').addClass('gm-pre')
      .html(ico + 'מכירה מוקדמת · ' + (GM_PRE.date ? 'צפי זמינות במלאי ' + GM_PRE.date : 'צפי אספקה בהמשך'));
  }
  window.gmApplyPreorder = applyPreorder;   /* נקרא גם מ-gmRenderBadges (IIFE אחר) */
  function extractShort() {
    var $raw = $('#gm-shortdesc-raw');
    var market = '', warranty = '', note = '', giftImgs = [], giftText = '', notes = [];
    var $marketEl = null, $giftEl = null;
    if ($raw.length) {
      /* הערת מציאון: בלוק .gm-outlet-note. מחלצים ומסירים מה-DOM לפני זיהוי פסקת
         השיווק — אחרת ה-<strong>מציאון</strong> שבתוכה נתפס כפסקת השיווק ודורס אותה. */
      var $note = $raw.find('.gm-outlet-note').first();
      if ($note.length) { note = $note.text().trim(); $note.remove(); }
      /* באנר מתנות (תג "מתנות ברכישה"): תמונות בתיאור הקצר שאינן באנר המשלוחים
         או אייקון המותג — מוצגות מתחת לפסקת השיווק. בלעדיהן הבאדג' בקטלוג מבטיח
         מתנה שהעמוד לא מראה. */
      $raw.find('img').each(function () {
        /* LiteSpeed lazy-load מחליף src ב-placeholder; הכתובת האמיתית ב-data-src */
        var src = $(this).attr('data-src') || $(this).attr('data-lazy-src') || $(this).attr('src') || '';
        if (!src || src.indexOf('data:') === 0) return;
        if (src.indexOf('Xnip2023') > -1 || src.indexOf('GREENMOBILE_PROFILE') > -1) return;
        /* תיאורים ישנים מכילים אייקוני קישוט זעירים (72×80) — באנר אמיתי רחב
           (700+). מסננים לפי מאפיין הרוחב; מי שאין לו נבדק שוב לפי הגודל
           האמיתי ב-GIFT_MIN_W אחרי הטעינה. */
        var w = parseInt($(this).attr('width'), 10);
        if (w && w < GIFT_MIN_W) return;
        giftImgs.push(src);
      });
      /* פורמט התיאורים של גלי: פסקת השיווק היא <strong> בתוך div — לא <p> */
      $raw.find('strong').each(function () {
        var t = $(this).text().trim();
        if (!t || /^(אחריות|תשלומים|משלוח)/.test(t)) return;
        /* שורת תשלום/פרומו ≠ פסקת המוצר — "חדש ! שלמו בהוראת קבע / תשלומים…"
           (iPhone Air) נתפסה כפסקת השיווק ופסקת המוצר האמיתית נפלה לקופסה. */
        if (/תשלומים|הוראת קבע/.test(t)) return;
        if (!market) { market = t; $marketEl = $(this); return; }
        /* שורת מתנה מודגשת — נתפסת רק *אחרי* פסקת השיווק. אחרת פסקה שמזכירה
           "מתנה" (כמו ב-GTA 6) הייתה נגנבת לקוביית המתנה והתיאור נעלם. */
        if (!giftText && /מתנ/.test(t) && this !== $marketEl[0] && !$.contains($marketEl[0], this)) {
          giftText = t; $giftEl = $(this);
        }
      });
      $raw.find('p').each(function () {
        var txt = $(this).text().trim();
        if (!txt || $(this).find('img').length) return;
        if (/^אחריות|אחריות:/.test(txt)) { warranty = (txt.split(':')[1] || txt).trim(); }
        else if (/משלוח מהיר|אקספרס|^משלוח חינם/.test(txt)) { /* שורות שירות — לקוביות בלבד */ }
        else if (!market && txt.indexOf('תשלומים') < 0) { market = txt; $marketEl = $(this); }
      });
      /* ── שורות מידע נוספות: מכירה מוקדמת, תאריך אספקה, "קוד להורדה בלבד" ──
         עד כה נמשכו רק אלמנטים מוכרים (<strong> ו-<p>), וכל טקסט חופשי מופרד
         ב-<br> נזרק בשקט — כולל גילויים מחייבים ללקוח. ההיגיון כאן הפוך
         וחסין-לעתיד: מסירים את מה שכבר טופל, וכל מה שנשאר — מוצג. */
      if ($marketEl) $marketEl.remove();
      if ($giftEl) $giftEl.remove();
      /* ⚠️ noscript חובה: LiteSpeed מזריק בו עותק של ה-<img> כ*טקסט*, ובלעדיו
         תגית ה-HTML הגולמית של באנר המשלוחים נקראת כשורת מידע. */
      $raw.find('img,noscript,style,script').remove();
      $raw.find('p,div,li').each(function () {
        var t = $(this).text().trim();
        /* שורת שירות = מתחילה בתווית ואינה עוטפת בלוקים אחרים (עד ~250 תווים).
         * li נוסף 31/07 (החלה לכולם): באייפון שורות השירות הן <li> והגיעו
         * ל-.pinfo כשכפול של קוביות האמון. האחריות נשלפת לקובייה לפני ההסרה. */
        if (t.length < 250 && /^(אחריות|תשלומים|משלוח|שירות ושילוח)/.test(t)) {
          if (!warranty && /^אחריות/.test(t)) warranty = (t.split(':')[1] || t).trim();
          $(this).remove();
        }
      });
      ($('<div>').html(($raw.html() || '').replace(/<br\s*\/?>/gi, '\n')).text() || '')
        .split('\n').forEach(function (line) {
          var t = line.replace(/[ \t ]+/g, ' ').trim();
          if (t.length < 8 || notes.indexOf(t) > -1) return;
          if (/<[a-z!\/]/i.test(t)) return;              /* שריד תגיות — לא תוכן */
          notes.push(t);
        });
      var dm = (notes.join(' ') + ' ' + market).match(/אספקה[^\d]{0,14}(\d{1,2}[.\/]\d{1,2}[.\/]\d{2,4})/);
      if (dm) GM_PRE.date = dm[1];
      /* סמן נסתר <span class="gm-eta" data-eta="17/11/26"> בתיאור הקצר — תאריך בלי שורה גלויה כפולה */
      var em2 = /data-eta="([^"]+)"/.exec($raw.html() || '');
      if (em2) GM_PRE.date = em2[1];
      /* ── ⛔ אין יותר קופסת מידע (.pinfo) — אסי, 01/08: "רק פסקת מידע על
         המוצר, שורה גג 2, עם קרא עוד — לא בתוך קופסה. בכל המוצרים באתר".
         (הקופסה חזרה במוצרים עם כמה פסקאות מידע — הראשונה קודמה והשאר נפלו
         אליה.) לכן: **כל** שורות המידע מתאחדות לפסקה רצה אחת ב-#gmPshort,
         והקיפול לשתי שורות + "קרא עוד" חל על הכול. שורות השירות כבר סוננו
         לקוביות האמון; תאריך אספקה כבר חולץ ל-GM_PRE (applyPreorder). */
      /* אסי: "לא חייב פסקה אחת — שיראה אסתטי": שומרים על מבנה פסקאות בתוך
         #gmPshort; הקיפול (‎-webkit-line-clamp‎ על המכל) חוצה פסקאות. */
      notes = notes.map(function (t) {
        /* אמוג'י מגיעים מהתוכן שהעלו — בממשק שלנו הסימון הוא SVG (מדריך המותג) */
        return t.replace(/^(?:[\uD800-\uDBFF][\uDC00-\uDFFF]|[←-⯿️‍])+\s*/, '').trim();
      }).filter(Boolean);
    }
    if (market || notes.length) {
      var $ps0 = $('#gmPshort').empty();
      if (market) $('<p></p>').text(market).appendTo($ps0);
      notes.forEach(function (t) { $('<p></p>').text(t).appendTo($ps0); });
      notes = [];
    } else { $('#gmPshort').remove(); }
    var $anchor = $('#gmPshort').length ? $('#gmPshort') : $('.pricebox');
    applyPreorder();
    if (giftImgs.length || giftText) {
      var $g = $('<div class="pgift"></div>');
      if (giftText) {
        $('<div class="pgift-t"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" width="18" height="18" aria-hidden="true"><rect x="3" y="8" width="18" height="4"/><path d="M5 12v8h14v-8"/><line x1="12" y1="8" x2="12" y2="20"/><path d="M12 8c-1.5-3.5-6-3.5-6-1s4.5 2.5 6 1zm0 0c1.5-3.5 6-3.5 6-1s-4.5 2.5-6 1z"/></svg><span></span></div>')
          .find('span').text(giftText).end().appendTo($g);
      }
      giftImgs.forEach(function (src) {
        /* בלי loading=lazy — תמונה דינמית עם lazy לא נטענת תחת LiteSpeed */
        $('<img alt="מתנה ברכישה">').attr('src', src)
          .on('load', function () {                    /* גיבוי לתמונה בלי מאפיין רוחב */
            if (this.naturalWidth && this.naturalWidth < GIFT_MIN_W) $(this).remove();
            if (!$g.children().length) $g.remove();
          })
          .on('error', function () { $(this).remove(); if (!$g.children().length) $g.remove(); })
          .appendTo($g);
      });
      $g.insertAfter($anchor);
    }
    if (note) {
      var txt = note.replace(/^\s*מציאון\s*[–\-]\s*/, '');   /* התווית מגיעה מהעיצוב */
      $('<div class="pnote"><b>מציאון</b><span></span></div>')
        .find('span').text(txt).end()
        .insertBefore($('#gmPshort').length ? $('#gmPshort') : $('.gm-atc'));
    }
    return { warranty: warranty || 'שנה אחריות יבואן' };
  }

  /* ---------- קוביות אמון — התוכן הדינמי של המוקאפ ---------- */
  function ensureFourTrust() {
    /* התבנית שולחת 2 קוביות במובייל — משלימים ל-4 (התוכן ממולא דינמית) */
    $('.trust').each(function () {
      var $t = $(this);
      while ($t.find('.titem').length < 4) {
        var $src = $t.find('.titem').first();
        if (!$src.length) return;
        $t.append($src.clone());
      }
    });
  }
  /* הגיע מזאפ = משלוח חינם בכל סכום (אסי, 22/12/2026). בקופה מכריע השרת: סניפט "משלוח חינם מזאפ",
     שקורא את אותן שתי עוגיות. sa.zap.co.il הוא פאנל הסוחר שלנו ולא נחשב. */
  function gmFromZap() {
    var h = '';
    try { h = new URL(document.referrer).hostname; } catch (e) {}
    var ref = /^(www\.|m\.)?zap\.co\.il$/i.test(h), ck = document.cookie || '';
    try { ck = decodeURIComponent(ck); } catch (e) {}
    var on = ref || /(^|; )gm_from_zap=1/.test(ck) || /sbjs_current=[^;]*src=(www\.|m\.)?zap\.co\.il/i.test(ck);
    if (ref) document.cookie = 'gm_from_zap=1; max-age=604800; path=/; secure; samesite=lax';
    return on;
  }
  gmFromZap();
  function buildTrust(warranty) {
    ensureFourTrust();
    var price = 0;
    var m = ($('.pricebox .price').text().match(/[\d,]+/) || [''])[0].replace(/,/g, '');
    price = parseInt(m, 10) || 0;
    /* ⚠️ "משלוח חינם" אינו נגזרת של מחיר בלבד. מוצרים במחלקת "משלוח כבד"
       (כיסאות גיימינג, רמקולים גדולים) מגיעים ישירות מהמחסן ומוחרגים
       מהמשלוח החינם — 17 מוצרים הציגו הבטחה שהקופה סותרת, ולקוחה נטשה
       עגלה בגלל זה (מיכל, 07/08/2026). מחלקת המשלוח מגיעה מהתבנית
       (data-shipclass); בהיעדרה נשמרת ההתנהגות הישנה.
       ⚠️ הרף 499 — מיושר ל-fs_method_rules ב-WooCommerce (הורד מ-500 ב-21/10/2026). */
    var NO_FREE = { 'heavy-products': 1 };
    var scls = ($('.gm-pdp-wrap').attr('data-shipclass') || '').trim();
    var free = (price >= 499 || gmFromZap()) && !NO_FREE[scls];
    var cubes = [
      { t: free ? 'משלוח חינם' : 'משלוח רגיל',
        s: NO_FREE[scls] ? 'נשלח ישירות מהמחסן · עלות בקופה'
                         : (free ? '1–6 ימי עסקים' : '1–6 ימי עסקים · חינם מעל ₪499') },
      { t: 'משלוח באותו היום', s: 'בהזמנה עד 13:00 · א׳–ה׳ · ₪89 · ב״ש–חיפה' },
      { t: 'עד 12 תשלומים', s: 'אשראי · 3 ללא ריבית' },
      { t: 'אחריות', s: warranty }
    ];
    $('.trust').each(function () {
      $(this).find('.titem').each(function (i) {
        var c = cubes[i % 4];
        var $tx = $(this).find('.t-tx');
        var target = $tx.length ? $tx : $(this);
        target.html('<b>' + esc(c.t) + '</b><span>' + esc(c.s) + '</span>');
      });
    });
  }

  /* ---------- מיני-סל (דרור) — הסל האמיתי דרך Store API ---------- */
  var cartNonce = null;
  function storeNonce() {
    if (cartNonce) return Promise.resolve(cartNonce);
    return window.gmCartGet()
      .then(function (c) { cartNonce = window.gmCartNonce; drawerRender(c); return cartNonce; });
  }
  function cartOp(path, payload) {
    return storeNonce().then(function (n) {
      return fetch('/wp-json/wc/store/v1/cart/' + path, {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'Nonce': n }, body: JSON.stringify(payload)
      });
    }).then(function (r) { cartNonce = r.headers.get('Nonce') || cartNonce; return r.json(); });
  }
  function money(cents, minor) { return '‏₪' + (cents / Math.pow(10, minor)).toLocaleString('en-US'); }
  function drawerRender(c) {
    if (!c || !c.totals) return;
    drawerEnsure();                      /* הרינדור הראשון עשוי להקדים את יצירת הדרור */
    var $items = $('#cartItems'); if (!$items.length) return;
    var minor = c.totals.currency_minor_unit || 0;
    var count = 0;
    if (!(c.items || []).length) $items.html('<div class="cart-empty">הסל ריק</div>');
    else $items.html(c.items.map(function (it, i) {
      count += it.quantity;
      var img = (it.images && it.images[0]) ? it.images[0].thumbnail : '';
      var varTxt = (it.variation || []).map(function (v) { return v.value; }).join(' · ');
      return '<div class="citem" data-key="' + it.key + '"><img class="citem-img" src="' + img + '" alt="">' +
        '<div class="citem-main"><div class="citem-nm">' + esc(dec(it.name)) + '</div>' +
        (varTxt ? '<div class="citem-var">' + esc(dec(varTxt)) + '</div>' : '') +
        '<div class="citem-bottom"><div class="cqty"><button data-d="-1">−</button><span>' + it.quantity + '</span><button data-d="1">+</button></div>' +
        '<span class="citem-pr">' + money(it.totals.line_total, minor) + '</span></div></div>' +
        '<button class="citem-rm" aria-label="הסר"><svg viewBox="0 0 24 24" style="width:16px;height:16px;fill:none;stroke:currentColor;stroke-width:2"><line x1="6" y1="6" x2="18" y2="18"/><line x1="18" y1="6" x2="6" y2="18"/></svg></button></div>';
    }).join(''));
    $('#cartSubtotal').text(money(+c.totals.total_items, minor));
    $('.cart-count-n').text(count);
    $('.mcart-b').text(count);
    $('.cart-pill').html($('.cart-pill svg').prop('outerHTML') + ' הסל שלי (' + count + ')');
    /* ⚠️ הזכאות מגיעה מהשרת (extensions.gm) ולא מחושבת כאן: פריטים במחלקת
       "משלוח כבד" מוחרגים מהמשלוח החינם, וה-Store API אינו חושף מחלקת
       משלוח לחזית. פס שהראה "קיבלת משלוח חינם!" על כיסא ב-589 ש"ח גרם
       לנטישת עגלה (אסי, 07/08/2026). בלי התוסף — נשמרת ההתנהגות הישנה. */
    var gmx = (c.extensions && c.extensions.gm) || null;
    var sub = (+c.totals.total_items) / Math.pow(10, minor);
    var TH = gmx ? +gmx.threshold : 500, $ship = $('#cartShip');
    var elig = gmx ? +gmx.eligible_subtotal : sub;
    var okFree = gmx ? !!gmx.qualifies : (sub >= TH);
    if (gmx && gmx.has_excluded && !okFree)
      $ship.html('<b>חלק מהפריטים נשלחים ישירות מהמחסן</b><div class="cart-ship-note">עלות המשלוח שלהם מחושבת בקופה</div>');
    else if (okFree) $ship.html('<b>קיבלת משלוח חינם!</b><div class="bar"><div class="fill" style="width:100%"></div></div>');
    else $ship.html('עוד <b>‏₪' + (TH - elig).toLocaleString('en-US') + '</b> ותיהנו ממשלוח חינם<div class="bar"><div class="fill" style="width:' + Math.min(100, Math.round(elig / TH * 100)) + '%"></div></div>');
    gmBpCartLine(sub);
  }
  /* וו רענון ציבורי — בעמוד מוצר gm-product.js הוא הבעלים של הסל (מודול
     ההדר יוצא כשיש .gm-atc), ולכן הוו חייב להיות גם כאן. בלעדיו הוספה
     מהירה מכפתורי הנפח (סניפט 41507) עדכנה את הסל בשרת אבל המונה נשאר
     קפוא — אסי ראה (0) והסיק שההוספה נשברה (03/08/2026). */
  window.gmCartRefresh = function () {
    /* אחרי שינוי בסל — תמיד טרי, אחרת המונה יציג את המצב שלפני ההוספה. */
    return window.gmCartGet(true)
      .then(function (c) { cartNonce = window.gmCartNonce || cartNonce; drawerRender(c); return c; });
  };
  function drawerEnsure() {
    if ($('#cartDrawer').length) return;
    $('body').append(
      '<div class="cart-overlay" id="cartOverlay"></div>' +
      '<aside class="cart-drawer" id="cartDrawer" aria-label="עגלת הקניות">' +
      '<div class="cart-head"><strong>הסל שלי (<span class="cart-count-n">0</span>)</strong>' +
      '<button class="mclose" id="cartClose" aria-label="סגור">×</button></div>' +
      '<div class="cart-added" id="cartAdded">✓ המוצר נוסף לסל</div>' +
      '<div class="cart-ship" id="cartShip"></div>' +
      '<div class="cart-items" id="cartItems"></div>' +
      '<div class="cart-foot"><div class="cart-subtotal"><span>סכום ביניים</span><span class="cs-amt" id="cartSubtotal">‏₪0</span></div>' +
      '<div class="cart-note">המשלוח מחושב בעמוד התשלום</div>' +
      gmBpCartHtml() +
      '<a class="btn primary cart-checkout" href="/מעבר-לתשלום/">מעבר לתשלום</a></div></aside>');
    $('#cartOverlay,#cartClose').on('click', closeDrawer);
  }
  /* ── שורת "תשלום חודשי" של Blender בתחתית המגירה ──
     מבוססת על סכום הסל (לא על מחיר המוצר בעמוד). הנתונים מ-window.gmBpCfg
     שמוזרק ב-wp_head ע"י סניפט 49143 (מטמון התמחור של התוסף, בלי קריאת API).
     אין cfg / הסל מתחת לסף Blender → השורה פשוט לא מוצגת.
     זהה למימוש ב-gm_nav.GM_HEADER_JS (המגירה של שאר האתר). */
  function gmBpCartHtml() {
    var C = window.gmBpCfg;
    if (!C || !C.opts || !C.opts.length) return '';
    var logo = C.logo ? '<img class="gm-bp-cart-logo skip-lazy" src="' + C.logo + '" alt="Blender" width="65" height="30" decoding="async" data-no-lazy="1">' : '';
    return '<div class="gm-bp-cart" id="gmBpCart" hidden>' + logo +
      '<span class="gm-bp-cart-txt">או בעד <b class="gm-bp-cart-t">0</b> תשלומים החל מ־<b class="gm-bp-cart-v">₪0</b> לחודש' +
      '<span class="gm-bp-cart-sub">הוראת קבע ללא תפיסת מסגרת</span></span></div>';
  }
  function gmBpCartLine(sub) {
    var el = document.getElementById('gmBpCart'); if (!el) return;
    var C = window.gmBpCfg;
    if (!C || !C.opts || !C.opts.length || !(sub > 0) || sub < (C.min || 1000) || (C.max && sub > C.max)) { el.hidden = true; return; }
    var best = null, i, pay;
    for (i = 0; i < C.opts.length; i++) {
      pay = Math.ceil(sub / C.opts[i].T + sub / 1000 * C.opts[i].K);
      if (!best || pay < best.v) best = { t: C.opts[i].T, v: pay };
    }
    if (!best) { el.hidden = true; return; }
    var t = el.querySelector('.gm-bp-cart-t'), v = el.querySelector('.gm-bp-cart-v');
    if (!t || !v) { el.hidden = true; return; }
    t.textContent = best.t; v.textContent = '₪' + best.v.toLocaleString('en-US');
    el.hidden = false;
  }
  function openDrawer(added) {
    drawerEnsure();
    $('#cartDrawer').addClass('open'); $('#cartOverlay').addClass('open');
    document.body.style.overflow = 'hidden';
    if (added) { var $a = $('#cartAdded'); $a.addClass('show'); clearTimeout(window._caT); window._caT = setTimeout(function () { $a.removeClass('show'); }, 2600); }
  }
  function closeDrawer() { $('#cartDrawer').removeClass('open'); $('#cartOverlay').removeClass('open'); document.body.style.overflow = ''; }
  $(document).on('click', '.citem .cqty button', function () {
    var $ci = $(this).closest('.citem'), d = +$(this).data('d');
    var q = parseInt($ci.find('.cqty span').text(), 10) + d;
    (q < 1 ? cartOp('remove-item', { key: $ci.data('key') }) : cartOp('update-item', { key: $ci.data('key'), quantity: q })).then(drawerRender);
  });
  $(document).on('click', '.citem-rm', function () {
    cartOp('remove-item', { key: $(this).closest('.citem').data('key') }).then(drawerRender);
  });
  /* הוספה לסל בלי לעזוב את העמוד → נפתח הדרור (כמו במוקאפ)
   * ⚠️ 30/07 ביצועים: המכשיר **וכל התוספות** בבקשה אחת. גרסה קודמת שלחה את
   * המכשיר בבקשה נפרדת ואחריה batch לתוספות; כל כתיבה לסל נועלת את ה-session
   * של WooCommerce ולכן הן הסתדרו בתור — ~9 שניות עד שכל השורות הופיעו.
   * ב-batch יחיד השרת מריץ אותן בזו אחר זו בתוך בקשה אחת ⇒ סבב אחד.
   * הסדר ב-batch שומר על הכלל: **המכשיר ראשון**; אם הוא נכשל — מסירים את
   * התוספות שכן נכנסו, כדי שלא תיווצר הזמנה עם אביזר בלבד. */
  /* ⚠️ 30/07 — הקליק על הכפתור **לא הגיע** אלינו: תוסף צד-שלישי (מאוגד ב-Jetpack
   * Boost) קושר click על .single_add_to_cart_button, עושה preventDefault ונכשל
   * ("Wasn't able to retrieve a productId") ⇒ הטופס לא נשלח ומאזין ה-submit שלנו
   * לא רץ בכלל. בדיקות עם dispatchEvent('submit') דילגו על שכבת הקליק והסתירו
   * את זה. לכן מאזין **בשלב ה-capture** על הכפתור: רץ לפני כל מאזין bubble,
   * עוצר הפצה, ומריץ את הזרימה שלנו. ⛔ לא להסיר לטובת submit בלבד. */
  document.addEventListener('click', function (ev) {
    var btn = ev.target && ev.target.closest ? ev.target.closest('.gm-atc .single_add_to_cart_button') : null;
    if (!btn || btn.classList.contains('disabled')) return;
    var form = btn.closest('form.cart');
    if (!form) return;
    ev.preventDefault();
    ev.stopPropagation();
    gmSubmitCart($(form));
  }, true);

  $(document).on('submit', '.gm-atc form.cart', function (e) {
    e.preventDefault();
    gmSubmitCart($(this));
  });

  /* ⚠️ 30/07 — למה לא nonce מהמטמון ולמה לא נופלים לשליחה נייטיבית:
   * הזרימה נכשלה בשקט והמפלט הריץ form.submit() ⇒ **הדף נטען מחדש והתוספות
   * נאבדו** (רק המכשיר נכנס). ה-nonce שנשמר בטעינת העמוד מתיישן (העמוד עצמו
   * מוגש ממטמון LiteSpeed/CF), ולכן ה-batch חוזר 403.
   * לכן: nonce **טרי** בכל שליחה, ומדרג נפילות שלא מרענן את הדף —
   * batch → סדרתי (cartOp) → ורק כמפלט אחרון שליחה נייטיבית. */
  function gmSubmitCart($form) {
    var pid = +($form.find('input[name=variation_id]').val() || $form.find('button[name=add-to-cart]').val() || $form.data('product_id') || 0);
    if (!pid) { $form.off('submit')[0].submit(); return; }
    var qty = +($form.find('input.qty').val() || 1);
    var $btn = $form.find('.single_add_to_cart_button').addClass('gm-busy');
    var addIds = Object.keys(GM_AD_SEL);
    var done = function () { $btn.removeClass('gm-busy'); };

    /* ⚡ פידבק מיידי: הדרור נפתח עם שורת "מוסיף לסל…" ברגע הלחיצה, ומתמלא
     * כשהתשובה חוזרת. הוספה של מוצר-וריאציה + תוספות לוקחת ל-WooCommerce
     * ~5 שניות מאחורי Cloudflare — זה עלות הפלטפורמה, לא הקוד; אבל אין סיבה
     * שהמשתמש יסתכל על כפתור דומם. ⛔ לא מציגים שורות מדומות, רק חיווי. */
    drawerEnsure();
    $('#cartItems').html('<div class="cart-empty">מוסיף לסל…</div>');
    openDrawer(false);
    var finish = function (cart) {
      gmAdClear();
      if (cart && cart.items) { drawerRender(cart); }
      done();
    };
    /* מסלול ב׳: בקשות נפרדות — אמין, איטי יותר. המכשיר ראשון תמיד. */
    var seqPath = function () {
      return cartOp('add-item', { id: pid, quantity: qty }).then(function (c) {
        if (!c || !c.items) throw new Error('device');
        if (!addIds.length) return c;
        return gmAdSeq(addIds).then(function (c2) { return (c2 && c2.items) ? c2 : c; });
      });
    };

    /* ⚡ סבב אחד: המכשיר + התוספות + **קריאת הסל** — הכל בתוך ה-batch, כך שאין
     * צורך ב-GET נוסף אחריו. ה-nonce מנוסה קודם מהמטמון; רק אם חזר 403
     * מרעננים ומנסים שוב (חוסך סבב שלם במקרה הרגיל). */
    var runBatch = function (n) {
      var reqs = [{ method: 'POST', path: '/wc/store/v1/cart/add-item', body: { id: pid, quantity: qty } }];
      addIds.forEach(function (id) {
        var b = gmAdBody(id);
        if (b) reqs.push({ method: 'POST', path: '/wc/store/v1/cart/add-item', body: b });
      });
      reqs.push({ method: 'GET', path: '/wc/store/v1/cart' });
      return fetch('/wp-json/wc/store/v1/batch', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'Nonce': n },
        body: JSON.stringify({ requests: reqs })
      }).then(function (r) {
        cartNonce = r.headers.get('Nonce') || cartNonce;
        if (r.status === 403) { var e = new Error('nonce'); e.nonce = true; throw e; }
        if (r.status !== 200 && r.status !== 207) throw new Error('batch ' + r.status);
        return r.json();
      }).then(function (d) {
        var rs = (d && d.responses) || [];
        if (!rs.length || !rs[0] || !rs[0].status || rs[0].status >= 300) throw new Error('device in batch');
        var cart = rs[rs.length - 1] && rs[rs.length - 1].body;
        if (!cart || !cart.items) throw new Error('no cart in batch');
        var have = {};
        cart.items.forEach(function (it) { have[it.id] = true; });
        var missing = addIds.filter(function (id) { return !have[+id]; });
        if (!missing.length) return cart;
        return gmAdSeq(missing).then(function (c2) { return (c2 && c2.items) ? c2 : cart; });
      });
    };
    storeNonce()
      .then(runBatch)
      .catch(function (err) {
        if (!err || !err.nonce) throw err;
        return window.gmCartGet(true)
          .then(function () { cartNonce = window.gmCartNonce || cartNonce; return runBatch(cartNonce); });
      })
      .then(finish)
      .catch(function () {
        /* ⛔ לא מרעננים — מנסים במסלול הסדרתי */
        seqPath().then(finish, function () { done(); $form.off('submit')[0].submit(); });
      });
  }

  /* ───── תוספות להזמנה (30/07/2026) ─────
   * הצ׳יפים מרונדרים ע"י תוסף greenmobile-addons — רק אלה שיש להם תוספות למוצר.
   *
   * ⚖️ **מודל "בחירה מוקדמת" ולא הוספה מיידית** (החלטה 30/07, אחרי שאלת אסי
   *    "כדי לא למכור בנפרד מגן מסך… הוספה של תוספת תוסיף את הוריאציה של המכשיר"):
   *    סימון תוספת **לא** נוגע בסל. הכל נכנס יחד בלחיצה על "הוספה לסל" — קודם
   *    המכשיר, אחריו התוספות. זה משיג את מה שאסי רצה (⛔ אין הזמנה שמכילה רק
   *    מגן מסך במחיר-חבילה) **בלי** תופעת הלוואי של הוספת מכשיר ב-₪5,000 לסל
   *    כתגובה ללחיצה על אביזר ב-₪69. זו גם הסיבה שהסל המהיר לא נפתח בבחירה —
   *    אין מה להראות, עוד לא נוסף כלום (אסי: "אין סיבה שבחירה ראשונה תפתח את
   *    הסל המהיר").
   *    ⚠️ המצב מקומי לעמוד ולא נגזר מהסל — בכוונה. אין "מסומן" שנשאר מביקור קודם.
   */
  var GM_AD_SEL = {};               /* product_id -> true (תוספות שנבחרו, טרם בסל) */
  var GM_ATC_BASE = 'הוספה לסל';
  function gmAdCount() { return Object.keys(GM_AD_SEL).length; }
  function gmAdLabel() {
    var $l = $('.gm-atc .single_add_to_cart_button .gm-atc-lab');
    if (!$l.length) return;
    var n = gmAdCount();
    $l.text(n ? GM_ATC_BASE + ' · סה״כ ' + (n + 1) + ' מוצרים' : GM_ATC_BASE);
  }
  /* צ׳יפ: מחליף קבוצה. לחיצה חוזרת על הפעיל סוגרת. */
  /* גובה אזור הגלילה = **בדיוק שתי שורות שלמות**. הגובה היה קבוע (266px),
   * וכשהכרטיסיות התארכו (שורת עיגולי הצבע) הכרטיסיה בשורה השנייה נחתכה
   * (אסי, 10/08: "צריך לראות 2 כרטיסיות מלאות"). מחשבים מהגובה בפועל, לכל
   * צ׳יפ בנפרד — לצ׳יפ עם בורר צבע כרטיסיות גבוהות יותר. */
  function gmAdFit() {
    var $g = $('.gm-ad-grid.on'); if (!$g.length) return;
    var $cards = $g.children('.gm-ad-card'); if (!$cards.length) return;
    var h = 0;
    $cards.each(function () { h = Math.max(h, this.getBoundingClientRect().height); });
    if (!h) return;
    var gap = parseFloat($g.css('row-gap'));
    if (!gap || isNaN(gap)) gap = 18;
    var $s = $('.gm-ad-scroll');
    var pad = parseFloat($s.css('padding-bottom')) || 0;
    /* שתי שורות + הרווח ביניהן + הריפוד התחתון — בלי שארית של שורה שלישית */
    $s.css('max-height', Math.ceil(h * 2 + gap + pad) + 'px');
  }
  $(window).on('resize', (function () {
    var t; return function () { clearTimeout(t); t = setTimeout(gmAdFit, 150); };
  })());
  /* התמונות נטענות בעצלתיים ⇒ הגובה מתייצב מאוחר */
  $(function () { gmAdFit(); setTimeout(gmAdFit, 400); setTimeout(gmAdFit, 1200); });

  $(document).on('click', '.gm-ad-chip', function () {
    var $b = $(this), chip = $b.data('chip'), was = $b.hasClass('on');
    $('.gm-ad-chip').removeClass('on');
    $('.gm-ad-grid').removeClass('on');
    if (!was) {
      $b.addClass('on');
      $('.gm-ad-grid[data-for="' + chip + '"]').addClass('on');
      var sc = document.querySelector('.gm-ad-scroll');
      if (sc) sc.scrollTop = 0;     /* אחרת נכנסים לקבוצה חדשה בגלילה של הקודמת */
    }
    gmAdFit();                      /* גובה שתי שורות משתנה בין הצ׳יפים */
  });
  /* כרטיסיה: לחיצה בכל מקום מסמנת, לחיצה נוספת מסירה. ריבוי צ׳יפים נשמר כי
     הסימון יושב על ה-DOM ועל GM_AD_SEL, ולא נמחק במעבר בין קבוצות. */
  /* ⚠️ תוספת שמשויכת לכמה צ׳יפים מרונדרת כ**כמה כרטיסיות** עם אותו data-id.
   * עדכון הכרטיסיה שנלחצה בלבד יצר באג: סימון ב"חבילות" ואז לחיצה על אותה
   * תוספת ב"כיסויים" ביטלה את הבחירה, והמונה חזר לאחור. לכן כל המופעים. */
  function gmAdMark(id, on) {
    if (on) { GM_AD_SEL[id] = true; } else { delete GM_AD_SEL[id]; }
    $('.gm-ad-card[data-id="' + id + '"]')
      .toggleClass('added', on).attr('aria-pressed', on ? 'true' : 'false')
      .find('.gm-ad-add').text(on ? '✓' : '+');
  }
  /* v0.8.0 — "כלול עם המכשיר" (אסי, 26/11/2026): בצ׳יפ שיש בו כרטיסיה כלולה
   * (data-incl) הכרטיסיות הן **בחירה אחת** — חלופה מחליפה את הכלולה, וביטול
   * החלופה מחזיר אותה. אסי: "החלפה במקום הברירת מחדל". השרת אוכף את אותו כלל. */
  function gmAdPeers(id) {
    var peers = {};
    $('.gm-ad-grid').each(function () {
      var $g = $(this);
      if (!$g.find('.gm-ad-card[data-incl="1"]').length) return;
      if (!$g.find('.gm-ad-card[data-id="' + id + '"]').length) return;
      $g.find('.gm-ad-card').each(function () {
        var x = +$(this).data('id'); if (x && x !== id) peers[x] = true;
      });
    });
    return Object.keys(peers).map(Number);
  }
  /* ברירת המחדל: כל כלולה מסומנת, אלא אם נבחרה חלופה באותה קבוצה */
  function gmAdDefaults() {
    $('.gm-ad-card[data-incl="1"]').each(function () {
      var id = +$(this).data('id'); if (!id) return;
      if (!gmAdPeers(id).some(function (p) { return GM_AD_SEL[p]; })) gmAdMark(id, true);
    });
  }
  function gmAdToggle($c) {
    var id = +$c.data('id'); if (!id) return;
    /* כרטיסיה עם בורר: בלי בחירה אין מה להוסיף — מפנים לבורר במקום לסמן */
    if (!GM_AD_SEL[id] && $c.attr('data-variable') === '1' && !$c.find('.gm-ad-sw.on').length) {
      $c.find('.gm-ad-picks').addClass('gm-ad-need');
      return;
    }
    /* הכלולה המסומנת נשארת — מחליפים אותה רק בבחירת חלופה */
    if (GM_AD_SEL[id] && $c.attr('data-incl') === '1') return;
    var on = !GM_AD_SEL[id];
    gmAdMark(id, on);
    if (on) { gmAdPeers(id).forEach(function (p) { gmAdMark(p, false); }); }
    else { gmAdDefaults(); }
    gmAdLabel();
  }
  $(document).on('click', '.gm-ad-card', function () { gmAdToggle($(this)); });
  $(document).on('keydown', '.gm-ad-card', function (e) {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); gmAdToggle($(this)); }
  });
  /* אתחול תווית הכפתור + מצב פתיחה. ⚠️ חייב להיות ב-IIFE הזה: GM_AD_SEL,
   * GM_ATC_BASE ו-gmAdLabel מקומיים לו. גרסה קודמת עשתה את זה ב-IIFE אחר,
   * שם gmAdLabel אינו מוגדר — ReferenceError שהפיל את שאר האתחול בשקט. */
  $(function () {
    var $btn = $('.gm-atc .single_add_to_cart_button');
    if ($btn.length && !$btn.find('.gm-atc-lab').length) {
      var lab = $.trim($btn.contents().filter(function () { return this.nodeType === 3; }).text()) || 'הוספה לסל';
      $btn.contents().filter(function () { return this.nodeType === 3; }).remove();
      lab = lab.split(' · ')[0];        /* אם נשארה סיומת מונה — לא לצבור עליה */
      $btn.append('<span class="gm-atc-lab">' + lab + '</span>');
      GM_ATC_BASE = lab;
    }
    GM_AD_SEL = {};                    /* מצב פתיחה דטרמיניסטי */
    $('.gm-ad-card').removeClass('added').attr('aria-pressed', 'false')
      .find('.gm-ad-add').text('+');
    /* צ׳יפ אישור על כרטיסיה מסומנת (אסי 31/07, רפרנס גו מובייל): הכפתור עם
     * המונה רחוק מהכרטיסיות — "זה יסיר שאלות אם התווסף או לא". הנוסח: "התווסף לסל" (אסי, 31/07). מוזרק כאן ולא בתוסף — בלי גלגול ZIP. */
    $('.gm-ad-card').each(function () {
      if (!$(this).find('.gm-ad-flag').length) {
        $(this).append('<span class="gm-ad-flag" aria-hidden="true">' +
          '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><polyline points="4 12.5 10 18.5 20 6.5"/></svg>' +
          ($(this).attr('data-incl') === '1' ? 'כלול עם המכשיר' : 'התווסף לסל') + '</span>');
      }
    });
    gmAdDefaults();
    gmAdLabel();
  });

  /* הוספת התוספות שנבחרו — **בבקשה אחת**.
   * ⚠️ 30/07: הגרסה הראשונה שרשרה בקשה נפרדת לכל תוספת, וכל אחת היא סבב מלא
   * מול WP מאחורי Cloudflare ⇒ אסי חיכה ~20 שניות עד שהמיני-עגלה נפתחה.
   * Store API תומך ב-/batch: כל התוספות בסבב אחד. אם ה-batch נכשל (גרסת
   * WooCommerce ללא תמיכה) — נפילה חזרה לשרשרת, כדי שלא נשבור פונקציונליות. */
  /* v0.6.0 — כרטיסיה של מוצר קיים יכולה להיות **וריאציה** (DualSense לבן)
   * או הורה עם בורר בתוך הכרטיסיה. Store API מקבל את מזהה הוריאציה, ואם יש
   * לנו את המאפיינים — שולחים גם אותם, כי וריאציה עם מאפיין "כל" לא נפתרת
   * בלעדיהם. מחזיר null כשחסרה בחירה בבורר. */
  function gmAdBody(cardId) {
    var $c = $('.gm-ad-card[data-id="' + cardId + '"]').first();
    var id = +cardId, attrs = null;
    if ($c.length && $c.attr('data-variable') === '1') {
      var $on = $c.find('.gm-ad-sw.on').first();
      if (!$on.length) return null;
      id = +$on.attr('data-v');
      var oa = $on.attr('data-attrs');
      if (oa) { try { attrs = JSON.parse(oa); } catch (e) { attrs = null; } }
    } else if ($c.length && $c.attr('data-attrs')) {
      try { attrs = JSON.parse($c.attr('data-attrs')); } catch (e) { attrs = null; }
    }
    var body = { id: id, quantity: 1 };
    if (attrs && typeof attrs === 'object') {
      var arr = [];
      Object.keys(attrs).forEach(function (k) {
        if (attrs[k] !== '' && attrs[k] != null) arr.push({ attribute: k, value: String(attrs[k]) });
      });
      if (arr.length) body.variation = arr;
    }
    return body;
  }
  /* ⚠️ שורת הצבעים חייבת להיות **ילד ישיר של הכרטיסיה**: בתוך עמודת הטקסט
   * הצרה היא נשברה לשתי שורות ונכנסה לאזור ה-+ (אסי, 09/08). התוסף מרנדר
   * אותה בתוך הטקסט, ולכן מזיזים אותה כאן — בלי לגלגל גרסת תוסף. */
  function gmAdPicksOut() {
    $('.gm-ad-card > .gm-ad-txt .gm-ad-picks').each(function () {
      $(this).appendTo($(this).closest('.gm-ad-card'));
    });
  }
  $(function () { gmAdPicksOut(); });

  /* עיגול צבע: בוחר וריאציה, מחליף את תמונת הכרטיסיה ואת המחיר — ואינו
   * מסמן/מבטל את הכרטיסיה עצמה (הסימון נשאר לחיצה על הכרטיסיה). */
  $(document).on('click', '.gm-ad-sw', function (e) {
    e.stopPropagation(); e.preventDefault();
    var $b = $(this), $c = $b.closest('.gm-ad-card');
    $c.find('.gm-ad-sw').removeClass('on').attr('aria-pressed', 'false');
    $b.addClass('on').attr('aria-pressed', 'true');
    $c.find('.gm-ad-picks').removeClass('gm-ad-need');
    var img = $b.attr('data-img');
    if (img) {
      var $img = $c.find('img').first();
      /* ⚠️ טעינה עצלה: כשהתמונה עדיין לא נטענה, src מוחלף ע"י data-src
       * ברגע שהיא נכנסת לתצוגה — לכן מעדכנים את שניהם. */
      $img.attr('src', img).attr('data-src', img).removeAttr('srcset');
    }
    var pr = $b.attr('data-price');
    if (pr) {
      var $p = $c.find('.gm-ad-p').last();
      if ($p.length) $p.text('‏₪' + Math.round(+pr).toLocaleString('en-US'));
    }
  });
  $(document).on('keydown', '.gm-ad-sw', function (e) {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); $(this).trigger('click'); }
  });

  function gmAdClear() {
    GM_AD_SEL = {};
    $('.gm-ad-card').removeClass('added').attr('aria-pressed', 'false')
      .find('.gm-ad-add').text('+');
    gmAdDefaults();                  /* הכלולה חוזרת להיות מסומנת להוספה הבאה */
    gmAdLabel();
  }
  function gmAdSeq(ids) {
    return ids.reduce(function (chain, id) {
      var b = gmAdBody(id);
      if (!b) return chain;
      return chain.then(function () { return cartOp('add-item', b); });
    }, Promise.resolve());
  }
  function gmAdAddAll() {
    var ids = Object.keys(GM_AD_SEL);
    if (!ids.length) return Promise.resolve(null);
    return storeNonce().then(function (n) {
      return fetch('/wp-json/wc/store/v1/batch', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'Nonce': n },
        body: JSON.stringify({
          requests: ids.map(function (id) { return gmAdBody(id); })
            .filter(Boolean)
            .map(function (b) {
              return { method: 'POST', path: '/wc/store/v1/cart/add-item', body: b };
            })
        })
      }).then(function (r) {
        cartNonce = r.headers.get('Nonce') || cartNonce;
        /* 207 = multi-status; זו הצלחה תקינה של batch */
        if (r.status !== 200 && r.status !== 207) throw new Error('batch ' + r.status);
        /* ⚠️ תשובת add-item בתוך batch **אינה** מכילה את הסל. גרסה קודמת דרשה
         * body.items ולכן נפלה ל-fallback הסדרתי — 10 שניות במקום 1.5.
         * לכן: מושכים את הסל פעם אחת אחרי ה-batch, ומרפאים מה שלא נכנס. */
        return window.gmCartGet(true)
          .then(function (cart) {
            var have = {};
            (cart.items || []).forEach(function (it) { have[it.id] = true; });
            var missing = ids.filter(function (id) { return !have[+id]; });
            if (!missing.length) return cart;
            return gmAdSeq(missing).then(function (c2) { return (c2 && c2.items) ? c2 : cart; });
          });
      });
    }).catch(function () {
      return gmAdSeq(ids);   /* מפלט: batch לא נתמך בכלל */
    }).then(function (c) { gmAdClear(); return c; });
  }

  /* פיל הסל בהדר פותח את הדרור */
  $(document).on('click', '.cart-pill, .mcart', function (e) { e.preventDefault(); openDrawer(false); });

  /* ---------- init ---------- */
  $(function () {
    buildMatrix();
    /* אחרי ש-autoSelect (350ms) בחר דיפולט — מתקנים אם אזל, ואז מרעננים */
    setTimeout(function () { pickInStockDefault(); refreshSmart(); }, 700);
    buildSpec();
    var ex = extractShort();
    buildTrust(ex.warranty);
    storeNonce();  /* טוען את מצב הסל האמיתי לפיל ולדרור */
  });
})(jQuery);

/* ═══ r7: פלוס ירוק + באנר סיכום באפשרויות נוספות · מגן ירוק ולוגו גדול ב-Green Care ═══ */
(function ($) {
  'use strict';
  function linkedNote() {
    var $wrap = $('.gm-lp-wrap').first();
    if (!$wrap.length) return;
    var n = 0, sum = 0;
    $wrap.find('.gm-lp-tile.in-cart').each(function () {
      n++;
      var m = ($(this).find('.gm-lp-tile-price').text().match(/[\d,]+/) || [''])[0].replace(/,/g, '');
      sum += parseInt(m, 10) || 0;
    });
    var $note = $wrap.find('.gm-lp-note');
    if (!n) { $note.remove(); return; }
    if (!$note.length) { $note = $('<div class="gm-lp-note"></div>'); $wrap.append($note); }
    var lab = n === 1 ? 'נוסף אביזר אחד' : 'נוספו ' + n + ' אביזרים';
    $note.html('<svg viewBox="0 0 24 24" style="width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:2.2;stroke-linecap:round;stroke-linejoin:round"><path d="M4 12.5l5 5L20 6.5"/></svg> ' + lab + ' · +₪' + sum.toLocaleString('en-US'));
  }
  function gcIcon() {
    var $gc = $('.gm-svc-addons .addon.greencare');
    if (!$gc.length || $gc.find('.addon-ic').length) return;
    $gc.prepend('<span class="addon-ic"><svg viewBox="0 0 24 24" style="width:20px;height:20px;fill:none;stroke:#fff;stroke-width:1.9;stroke-linecap:round;stroke-linejoin:round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="M9 12l2 2 4-4"/></svg></span>');
  }
  $(function () { linkedNote(); gcIcon(); });
  setInterval(function () { linkedNote(); gcIcon(); }, 900);
})(jQuery);

/* ═══ swatches חדים ═══
   תוסף הסוואצ'ים מגיש את תמונת הצבע ב-50×50 (Photon `resize=50,50`) אבל היא
   מוצגת ב-~75px, ובמסך Retina (DPR 2) זה 150 פיקסלים פיזיים — הגדלה פי 3
   ולכן טשטוש. הממוזערות בגלריה חדות כי הן מקבלות 700×700.
   משדרגים את ה-URL ל-200×200 לפני הטעינה (הן lazy-loaded, אז אין fetch כפול). */
(function ($) {
  'use strict';
  var TARGET = 300;   // 76px × DPR 3 (אייפון) ≈ 230px — 200 עדיין רך (אסי 21/10)

  function sharpen(img) {
    ['src', 'data-src', 'data-lazy-src'].forEach(function (attr) {
      var v = img.getAttribute(attr);
      if (!v || v.indexOf('resize=') < 0) return;
      var up = v.replace(/([?&]resize=)\d+(%2C|,)\d+/i, '$1' + TARGET + '$2' + TARGET);
      if (up !== v) img.setAttribute(attr, up);
    });
  }

  function run() {
    document.querySelectorAll(
      '.variable-item-image, ul.variable-items-wrapper li.variable-item img'
    ).forEach(sharpen);
  }

  $(function () { run(); });
  /* התוסף מרנדר מחדש אחרי טעינת נתוני הוריאציות */
  $(document).on('wc_variation_form found_variation reset_data', run);
  setTimeout(run, 400);
  setTimeout(run, 1200);
})(jQuery);

/* ═══ gmSmartCombo: השלמת בוררים אוטומטית — לעולם לא נשארים במצב "ריק" ═══
   תוסף הסוואצ'ים מסמן ערך שלא קיים בצירוף הנוכחי כ-disabled, ולחיצה עליו
   מאפסת את *כל* הבחירות: בלי מחיר, בלי תמונה, כפתור מושבת. (אסי 10/08 —
   ירוק → 256GB רוקן את העמוד.)

   כאן אנחנו מיירטים את הלחיצה בשלב ה-capture, כלומר לפני התוסף, ובוחרים
   בעצמנו וריאציה מלאה: הערך שנלחץ הוא העוגן, ושאר התכונות נבחרות כך שישמרו
   כמה שיותר מהבחירה הקודמת (ומעדיפים מלאי). התוצאה תמיד צירוף חוקי אחד.

   ⚠️ WooCommerce בונה מחדש את רשימות האפשרויות בכל change, ולכן השמה של כל
   הערכים "בבת אחת" נמחקת — חייבים איפוס ואז ערך-אחרי-ערך, העוגן ראשון. */
(function ($) {
  'use strict';
  function form() { return $('form.variations_form').first(); }
  function variations() { var f = form(); return (f.length && f.data('product_variations')) || null; }
  function curSel() {
    var o = {};
    form().find('select[name^="attribute_"]').each(function () { o[this.name] = this.value; });
    return o;
  }
  function applyCombo(attrs, anchor) {
    var f = form();
    var names = Object.keys(attrs).sort(function (a, b) {
      return a === anchor ? -1 : (b === anchor ? 1 : 0);
    });
    /* ⚠️ הכל באותו מחזור (סינכרוני) — אסי 23/11/2026: בגרסה הקודמת היו
       80ms בין שלב לשלב, והדפדפן צייר את מצב-הביניים המאופס (מחיר-טווח בשתי
       שורות, כפתור אפור, תמונת ברירת-מחדל) → כל הטופס קפץ ~57px וחזר בכל
       לחיצה. ברצף סינכרוני אין צביעה באמצע; הסדר (עוגן ראשון) נשמר, ולכן
       בניית-מחדש של רשימות האפשרויות של WC עדיין עובדת. GM_VSWITCH מסמן
       למאזיני reset_data לא לצייר את מצב-הביניים, והגובה של אזור הוריאציה
       ננעל עד שאנימציות ה-show/hide של WC מסתיימות. */
    var $wrap = f.find('.single_variation_wrap');
    var h = $wrap.length ? $wrap[0].offsetHeight : 0;
    if (h) $wrap.css({ height: h + 'px', overflow: 'hidden' });
    f.addClass('gm-vswitching');   /* הכפתור לא מאפיר לרגע בזמן ש-WC מחליף (CSS) */
    window.GM_VSWITCH = true;
    try {
      f.find('select[name^="attribute_"]').val('').trigger('change');
      names.forEach(function (n) {
        var v = attrs[n];
        if (v) f.find('select[name="' + n + '"]').val(v).trigger('change');
      });
    } finally {
      window.GM_VSWITCH = false;
    }
    clearTimeout(applyCombo._t);
    applyCombo._t = setTimeout(function () {
      f.find('.single_variation_wrap').css({ height: '', overflow: '' });
      f.removeClass('gm-vswitching');
    }, 450);
  }
  function bestFor(attr, val) {
    var vars = variations();
    if (!vars) return null;
    var cur = curSel(), best = null, bestScore = -1;
    vars.forEach(function (v) {
      var a = v.attributes || {};
      if (a[attr] && a[attr] !== val) return;       /* "" אצל WC = כל ערך → מתאים */
      var score = v.is_in_stock ? 1 : 0;
      Object.keys(cur).forEach(function (n) {       /* לשמר כמה שיותר מהבחירה הקיימת */
        if (n !== attr && cur[n] && a[n] === cur[n]) score += 2;
      });
      if (score > bestScore) { bestScore = score; best = v; }
    });
    if (!best) return null;
    var out = {};
    Object.keys(cur).forEach(function (n) { out[n] = (best.attributes || {})[n] || cur[n] || ''; });
    out[attr] = val;
    return out;
  }
  document.addEventListener('click', function (e) {
    var it = e.target.closest && e.target.closest('.variable-item');
    if (!it || !it.closest('.gm-atc')) return;
    var wrap = it.closest('.variable-items-wrapper');
    if (!wrap) return;
    var attr = wrap.getAttribute('data-attribute_name');
    var val = it.getAttribute('data-value');
    if (!attr || !val || !variations()) return;
    var combo = bestFor(attr, val);
    /* ⚠️ אין שום וריאציה זמינה עם הערך הזה (למשל 2TB ב-iPhone 18 Pro בלי מחיר,
       23/11/2026): תוסף הסוואצ'ים היה מאפס את *כל* הבחירות ומשאיר את הטופס
       אפור. לחיצה כזו לא יכולה להוביל לרכישה — בולעים אותה. */
    if (!combo) { e.preventDefault(); e.stopPropagation(); return; }
    e.preventDefault(); e.stopPropagation();
    applyCombo(combo, attr);
  }, true);
})(jQuery);

/* ═══ בית לקוח (תג 3630): הפצה ישירה מהיבואן — אין "משלוח באותו היום", אין איסוף מסניף,
   ואין "במלאי · מוכן למשלוח" (אין מלאי פיזי בסניפים). הקופה כבר מסתירה אקספרס/איסוף
   (סניפט 46381) — אבל קוביות האמון בעמוד המוצר הבטיחו אותם (אסי, 19/10/2026: כיסא Dragon
   הציג "משלוח באותו היום"). התג נקרא מה-Store API הציבורי כדי לא לגעת בתבנית ה-PHP. ═══ */
(function ($) {
  var BEIT_TAG = 3630;
  /* זמן אספקה מהספק לוריאציה (דוח מלאי שבועי — "ניתן לעדכן 21 ימי עסקים"):
     סמן <span class="gm-lead" data-days="21"> בתיאור הוריאציה. */
  var LEAD = null;
  var m = (document.body.className || '').match(/postid-(\d+)/);
  if (!m) return;
  function cube($c, t, s) {
    var $tx = $c.find('.t-tx'), $t = $tx.length ? $tx : $c;
    $t.html('<b>' + t + '</b><span>' + s + '</span>');
  }
  function apply() {
    var days = LEAD ? LEAD + ' ימי עסקים' : '1–6 ימי עסקים';
    $('.trust').each(function () {
      var $c = $(this).find('.titem').eq(1);
      if ($c.length) cube($c, LEAD ? 'זמן אספקה' : 'משלוח עד הבית',
                         LEAD ? 'עד ' + days + ' · הפצה ישירה מהיבואן' : 'הפצה ישירה מהיבואן · ' + days);
      $(this).find('.titem').each(function () {
        if (/באותו היום|איסוף/.test($(this).text())) cube($(this), 'משלוח עד הבית', 'הפצה ישירה מהיבואן · 1–6 ימי עסקים');
      });
    });
    var $i = $('.instk');
    if ($i.length && !$i.hasClass('oos') && !$i.hasClass('gm-pre') && !$i.hasClass('gm-eta')) {
      $i.addClass('gm-beit').html(LEAD ? '✓ זמין להזמנה · זמן אספקה עד ' + days
                                       : '✓ זמין להזמנה · משלוח עד הבית תוך ' + days);
    }
  }
  /* זמן האספקה של הוריאציה שכבר נבחרה בטעינה (found_variation של הטעינה קורה לפני שהמאזין נרשם) */
  function leadOf(v) {
    var lm = /gm-lead[^>]*data-days="(\d+)"/.exec((v && v.variation_description) || '');
    return lm ? lm[1] : null;
  }
  function currentLead() {
    var $f = $('form.variations_form');
    var vid = parseInt($f.find('input.variation_id, input[name="variation_id"]').val(), 10);
    var vs = $f.data('product_variations') || [];
    for (var i = 0; i < vs.length; i++) if (vs[i].variation_id === vid) return leadOf(vs[i]);
    return null;
  }
  /* זיהוי "בית לקוח": תג 3630 מה-Store API. בטיוטה/תצוגה מקדימה ה-API מחזיר 404 (אסי 19/10: שולחן Z
     בטיוטה הציג "משלוח באותו היום") → מוצר כבד בטיוטה מטופל כבית לקוח. */
  /* (3) מחלקת משלוח heavy-products מהתבנית: בקופה אקספרס מוסר לכל מוצר כבד (סניפט 46399),
     ולכן "משלוח באותו היום" שגוי לכל כבד. בטיוטה (Store API=404) כבד ⇒ מטופל כבית לקוח. */
  var HEAVY = ($('.gm-pdp-wrap').attr('data-shipclass') || '').trim() === 'heavy-products';
  /* ⛔ לא לזהות לפי הטקסט "משלוח לבית לקוח" בתיאור הקצר — הוא נשאר גם אחרי שהמוצר חזר למלאי
     והתג הוסר (Corsair TC-100, 19/10). מקור האמת = התג. */
  fetch('/wp-json/wc/store/v1/products/' + m[1], { credentials: 'same-origin' })
    .then(function (r) { return r.ok ? r.json() : (HEAVY ? { tags: [{ id: BEIT_TAG }] } : null); })
    .catch(function () { return HEAVY ? { tags: [{ id: BEIT_TAG }] } : null; })
    .then(function (p) {
      var beit = !!p && (p.tags || []).some(function (t) { return t.id === BEIT_TAG || t.name === 'בית לקוח'; });
      if (!beit && HEAVY) {
        /* כבד שיש במלאי שלנו (בלי התג): אין אקספרס, יש משלוח כבד + איסוף — רק מחליפים את קוביית האקספרס */
        var heavyCube = function () {
          $('.trust .titem').each(function () {
            if (/באותו היום/.test($(this).text())) cube($(this), 'משלוח כבד עד הבית', '1–6 ימי עסקים · או איסוף מסניף');
          });
        };
        heavyCube(); setTimeout(heavyCube, 900);
        $(document).on('found_variation reset_data', 'form.variations_form', function () { setTimeout(heavyCube, 250); });
        return;
      }
      if (!beit) return;
      window.GM_BEIT = true;
      LEAD = currentLead();
      document.body.classList.add('gm-beit');
      apply();
      setTimeout(apply, 900);   /* אחרי buildTrust/refreshSmart של הטעינה */
      $(document).on('found_variation', 'form.variations_form', function (e, v) {
        LEAD = leadOf(v);
        setTimeout(apply, 250);
      });
      $(document).on('reset_data', 'form.variations_form', function () { LEAD = null; setTimeout(apply, 250); });
      $(document).on('click', '.gm-atc .variable-item', function () { setTimeout(apply, 300); });
    })
    .catch(function () {});
})(jQuery);
