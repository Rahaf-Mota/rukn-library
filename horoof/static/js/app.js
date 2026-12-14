/* حروف — page behaviour: click sounds (Web Audio, mutable), ratings/favourites/status, goal picker, toasts. */
(function () {
  "use strict";
  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };
  var csrf = ($('meta[name="csrf-token"]') || {}).content || "";
  var loggedIn = document.body.dataset.auth === "1";

  /* ---------- sound ---------- */
  var KEY = "horoof.sound", ctx = null, enabled = true;
  try { enabled = localStorage.getItem(KEY) !== "off"; } catch (e) {}
  function audio() {
    if (!ctx) { var C = window.AudioContext || window.webkitAudioContext; if (C) { try { ctx = new C(); } catch (e) {} } }
    if (ctx && ctx.state === "suspended") ctx.resume();
    return ctx;
  }
  function tone(freq, start, dur, type, gain) {
    var c = audio(); if (!c || !enabled) return;
    var t0 = c.currentTime + start, o = c.createOscillator(), g = c.createGain();
    o.type = type || "sine"; o.frequency.setValueAtTime(freq, t0);
    g.gain.setValueAtTime(0.0001, t0);
    g.gain.exponentialRampToValueAtTime(gain || 0.08, t0 + 0.008);
    g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
    o.connect(g); g.connect(c.destination); o.start(t0); o.stop(t0 + dur + 0.02);
  }
  var sound = {
    click: function () { tone(740, 0, 0.06, "triangle", 0.06); },
    success: function () { tone(660, 0, 0.1, "sine", 0.08); tone(990, 0.09, 0.16, "sine", 0.08); },
    star: function (n) { tone(500 + n * 90, 0, 0.12, "sine", 0.08); },
    error: function () { tone(220, 0, 0.18, "sawtooth", 0.05); }
  };
  function syncSoundButton() {
    var b = $("[data-sound-toggle]"); if (!b) return;
    b.setAttribute("aria-pressed", enabled ? "true" : "false");
  }
  syncSoundButton();
  document.addEventListener("click", function (e) {
    var t = e.target.closest("[data-sound-toggle]");
    if (t) {
      enabled = !enabled; try { localStorage.setItem(KEY, enabled ? "on" : "off"); } catch (x) {}
      syncSoundButton(); if (enabled) sound.success(); return;
    }
    if (e.target.closest("a, button, label.chip, label.goal-tile, summary, .swatch")) sound.click();
  }, true);

  /* ---------- covers: a dataset cover is shown only after it really loaded; otherwise the Horoof placeholder stays ---------- */
  function coverFail(img) {
    var box = img.closest(".cover"); img.remove();
    var alt = box && box.getAttribute("data-alt");
    if (alt && !box.classList.contains("cover-generated")) {      /* the original failed: show the labelled alternative, if one exists */
      box.removeAttribute("data-alt"); box.classList.remove("has-photo"); box.style.aspectRatio = "";
      var lab = T("غلاف بديل مولّد بالذكاء الاصطناعي — الغلاف الأصلي غير متاح");
      var base0 = (box.getAttribute("aria-label") || "").split(" \u2014 ")[0];
      box.classList.add("cover-generated"); box.setAttribute("aria-label", base0 + " \u2014 " + lab);
      var sp = document.createElement("span"); sp.className = "cover-ai"; sp.textContent = lab; box.appendChild(sp);
      var im = document.createElement("img"); im.className = "cover-img cover-alt-img"; im.alt = ""; im.decoding = "async"; im.src = alt; box.appendChild(im);
      return;
    }
    if (box) {
      var base = box.getAttribute("aria-label") || "";
      if (box.classList.contains("cover-generated")) {            /* the picture failed: the AI label must go with it */
        box.classList.remove("cover-generated"); var ai = box.querySelector(".cover-ai"); if (ai) ai.remove();
        base = base.split(" \u2014 ")[0];
      }
      box.classList.add("cover-missing"); box.setAttribute("aria-label", base + " \u2014 " + T("الغلاف غير متاح")); var n = box.parentElement && box.parentElement.querySelector("[data-cover-note]"); if (n) n.hidden = false; }
  }
  function coverCheck(img) { if (!img.complete) return; if (img.naturalWidth >= 30) { img.classList.add("loaded"); var b = img.closest(".cover"); if (b) { b.classList.add("has-photo"); b.style.aspectRatio = img.naturalWidth + " / " + img.naturalHeight; } } else coverFail(img); }
  document.addEventListener("load", function (e) { if (e.target.matches && e.target.matches("img.cover-img")) coverCheck(e.target); }, true);
  document.addEventListener("error", function (e) { if (e.target.matches && e.target.matches("img.cover-img")) coverFail(e.target); }, true);
  $$("img.cover-img").forEach(coverCheck);

  /* ---------- toasts ---------- */
  function toast(msg, kind) {
    var box = $("#toasts"); if (!box) return;
    var el = document.createElement("div"); el.className = "toast " + (kind || ""); el.textContent = msg; box.appendChild(el);
    setTimeout(function () { el.remove(); }, 3200);
  }

  function undoToast(msg, onUndo) {
    var box = $("#toasts"); if (!box) return;
    var el = document.createElement("div"); el.className = "toast success"; el.appendChild(document.createTextNode(msg + " "));
    var b = document.createElement("button"); b.type = "button"; b.className = "toast-undo"; b.textContent = T("تراجع");
    b.addEventListener("click", function () { el.remove(); onUndo(); });
    el.appendChild(b); box.appendChild(el);
    setTimeout(function () { el.remove(); }, 8000);
  }

  /* ---------- i18n: strings come from the server in the page language (JSON in the body's data-i18n attribute); the Arabic source text is the key ---------- */
  var I18N = {};
  try { I18N = JSON.parse(document.body.getAttribute("data-i18n") || "{}") || {}; } catch (e) { I18N = {}; }
  function T(msg, params) {
    var s = Object.prototype.hasOwnProperty.call(I18N, msg) ? I18N[msg] : msg;
    return params ? s.replace(/\{(\w+)\}/g, function (m, k) { return params[k] != null ? params[k] : m; }) : s;
  }

  /* ---------- api ---------- */
  function api(path, body) {
    return fetch(path, {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: JSON.stringify(body)
    }).then(function (r) {
      return r.json().catch(function () { return { ok: false, error: T("استجابة غير متوقعة.") }; })
        .then(function (j) { j.http = r.status; return j; });
    }).catch(function () { return { ok: false, error: T("تعذّر الاتصال بالخادم. تحقق من الشبكة.") }; });
  }
  function needLogin() {
    toast(T("سجّل دخولك أولًا."), "error"); sound.error();
    setTimeout(function () { location.href = document.body.dataset.loginUrl + "?next=" + encodeURIComponent(location.pathname + location.search); }, 900);
  }
  function bookIdOf(el) { var h = el.closest("[data-book]"); return h ? parseInt(h.dataset.book, 10) : null; }
  function setBusy(el, on) { el.disabled = on; el.classList.toggle("loading", on); }

  document.addEventListener("click", function (e) {
    var star = e.target.closest("[data-rate]");
    if (star) {
      if (!loggedIn) return needLogin();
      var group = star.closest(".rate"), id = bookIdOf(star), n = parseInt(star.dataset.rate, 10);
      var already = star.getAttribute("aria-pressed") === "true";
      setBusy(star, true);
      api("/api/rate", { book_id: id, rating: already ? null : n }).then(function (res) {
        setBusy(star, false);
        if (!res.ok) { toast(res.error || T("تعذّر حفظ التقييم."), "error"); return sound.error(); }
        $$(".star", group).forEach(function (s) {
          var k = parseInt(s.dataset.rate, 10), on = res.rating && k <= res.rating;
          s.classList.toggle("on", !!on); s.setAttribute("aria-pressed", res.rating === k ? "true" : "false");
        });
        syncRating(id, res.rating);
        res.rating ? (sound.star(res.rating), toast(T("تم حفظ تقييمك: {n} من ٥", { n: res.rating }), "success")) : toast(T("أُزيل تقييمك"));
      });
      return;
    }
    var fav = e.target.closest("[data-fav]");
    if (fav) {
      if (!loggedIn) return needLogin();
      var on = fav.getAttribute("aria-pressed") !== "true"; setBusy(fav, true);
      api("/api/favorite", { book_id: bookIdOf(fav), on: on }).then(function (res) {
        setBusy(fav, false);
        if (!res.ok) { toast(res.error || T("تعذّر التحديث."), "error"); return sound.error(); }
        fav.classList.toggle("on", res.favorite); fav.setAttribute("aria-pressed", res.favorite ? "true" : "false");
        sound.success(); toast(res.favorite ? T("أُضيف إلى المفضلة") : T("أُزيل من المفضلة"), "success");
      });
      return;
    }
    var hd = e.target.closest("[data-hide]");
    if (hd) {
      if (!loggedIn) return needLogin();
      var mode = hd.dataset.hide, hid = bookIdOf(hd);
      var turnOn = mode === "remove" || (mode === "toggle" && hd.getAttribute("aria-pressed") !== "true");
      setBusy(hd, true);
      api("/api/hide", { book_id: hid, on: turnOn }).then(function (res) {
        setBusy(hd, false);
        if (!res.ok) { toast(res.error || T("تعذّر التحديث."), "error"); return sound.error(); }
        sound.success();
        if (mode === "toggle") {
          hd.classList.toggle("on", res.hidden); hd.setAttribute("aria-pressed", res.hidden ? "true" : "false");
          hd.textContent = res.hidden ? T("مخفي من توصياتي · إلغاء الإخفاء") : T("لا يهمني هذا الكتاب");
          return toast(res.hidden ? T("أُخفي من توصياتك") : T("أُعيد إلى توصياتك"), "success");
        }
        var card = hd.closest(".card.book"), grid = card && card.parentNode, next = card && card.nextSibling;
        if (card) card.remove();
        if (mode === "restore") return toast(T("أُعيد الكتاب إلى توصياتك"), "success");
        undoToast(T("لن يظهر هذا الكتاب في توصياتك."), function () {
          api("/api/hide", { book_id: hid, on: false }).then(function (r2) {
            if (!r2.ok) return toast(r2.error || T("تعذّر التراجع."), "error");
            if (card && grid && grid.isConnected) grid.insertBefore(card, next && next.parentNode === grid ? next : null);
            toast(T("تم التراجع"), "success");
          });
        });
      });
      return;
    }
    var st = e.target.closest("[data-status]");
    if (st) {
      if (!loggedIn) return needLogin();
      var value = st.dataset.status, active = st.getAttribute("aria-pressed") === "true"; setBusy(st, true);
      api("/api/status", { book_id: bookIdOf(st), status: active ? null : value }).then(function (res) {
        setBusy(st, false);
        if (!res.ok) { toast(res.error || T("تعذّر التحديث."), "error"); return sound.error(); }
        var id = bookIdOf(st);
        $$('[data-book="' + id + '"] [data-status]').forEach(function (b) {
          var is = res.status === b.dataset.status; b.setAttribute("aria-pressed", is ? "true" : "false"); b.classList.toggle("on", is);
        });
        syncPrompt(id, res.status, res.rating);
        sound.success(); toast(res.status === "read" ? T("سُجّل أنك قرأته") : res.status ? T("تم تحديث حالة القراءة") : T("أُزيلت الحالة"), "success");
        if (res.needs_rating) openRate(id, res.title, null);
      });
    }
  });

  /* ---------- rating helpers shared by the star rows and the completion dialog ---------- */
  function syncRating(id, rating) {
    $$('[data-book="' + id + '"] .star').forEach(function (s) {
      var k = parseInt(s.dataset.rate, 10), on = rating && k <= rating;
      s.classList.toggle("on", !!on); s.setAttribute("aria-pressed", rating === k ? "true" : "false");
    });
    $$('[data-book="' + id + '"] [data-status="read"]').forEach(function (b) {
      if (b.getAttribute("aria-pressed") === "true") { var p = b.closest("[data-book]").querySelector("[data-rate-prompt]"); if (p) p.hidden = !!rating; }
    });
  }
  function syncPrompt(id, status, rating) {
    $$('[data-book="' + id + '"] [data-rate-prompt]').forEach(function (p) { p.hidden = !(status === "read" && !rating); });
  }

  /* ---------- dialogs ---------- */
  function openDialog(d) { if (typeof d.showModal === "function") { if (!d.open) d.showModal(); } else d.setAttribute("open", ""); }
  function closeDialog(d) { if (typeof d.close === "function") { if (d.open) d.close(); } else d.removeAttribute("open"); }
  function say(el, msg, bad) { el.hidden = !msg; el.textContent = msg || ""; el.classList.toggle("bad", !!bad); }
  function pickStars(box, attr, n) {
    $$("[" + attr + "]", box).forEach(function (b) {
      var k = parseInt(b.getAttribute(attr), 10);
      b.classList.toggle("on", k <= n); b.setAttribute("aria-checked", k === n ? "true" : "false"); b.tabIndex = (k === n || (!n && k === 1)) ? 0 : -1;
    });
  }
  function arrowKeys(box, attr, setter) {
    box.addEventListener("keydown", function (e) {
      var cur = $$("[" + attr + '][aria-checked="true"]', box)[0], n = cur ? parseInt(cur.getAttribute(attr), 10) : 0, to = null;
      if (e.key === "ArrowLeft" || e.key === "ArrowDown") to = Math.max(1, n - 1 || 1);      /* stars run left-to-right (ltr row) */
      if (e.key === "ArrowRight" || e.key === "ArrowUp") to = Math.min(5, n + 1);
      if (to) { e.preventDefault(); setter(to); var t = $("[" + attr + '="' + to + '"]', box); if (t) t.focus(); }
    });
  }
  var BOOK_LABELS = { 1: T("لم يعجبني"), 2: T("مقبول بالكاد"), 3: T("جيد"), 4: T("أعجبني"), 5: T("رائع") };

  /* completion -> rating dialog ("لاحقًا" simply closes it) */
  var rd = $("#rate-dialog"), rdBook = null, rdValue = 0;
  function rdSet(n) {
    rdValue = n; pickStars($("#rd-stars"), "data-dlg-star", n);
    $("#rd-save").disabled = !n; $("#rd-hint").textContent = n ? T("{n} من ٥ — {label}", { n: n, label: BOOK_LABELS[n] }) : T("اختر عدد النجوم، أو اضغط «لاحقًا» وقيّمه في أي وقت.");
  }
  function openRate(id, title, current) {
    if (!rd) return;
    rdBook = id; $("#rd-book").textContent = title || ""; say($("#rd-status"), "");
    rdSet(current || 0); openDialog(rd);
    var f = $('#rd-stars [data-dlg-star][tabindex="0"]') || $("#rd-stars .star"); if (f) f.focus();
  }
  if (rd) {
    $("#rd-stars").addEventListener("click", function (e) { var b = e.target.closest("[data-dlg-star]"); if (b) { rdSet(parseInt(b.dataset.dlgStar, 10)); sound.star(rdValue); } });
    arrowKeys($("#rd-stars"), "data-dlg-star", rdSet);
    $("#rd-later").addEventListener("click", function () { closeDialog(rd); toast(T("يمكنك تقييم الكتاب لاحقًا من صفحته أو من ملفك.")); });
    $("#rd-save").addEventListener("click", function () {
      var btn = this; if (!rdValue) return say($("#rd-status"), T("اختر تقييمًا من ١ إلى ٥ أولًا."), true);
      setBusy(btn, true); say($("#rd-status"), T("جارٍ الحفظ…"));
      api("/api/rate", { book_id: rdBook, rating: rdValue }).then(function (res) {
        setBusy(btn, false);
        if (res.http === 401) { closeDialog(rd); return needLogin(); }
        if (!res.ok) { sound.error(); return say($("#rd-status"), res.error || T("تعذّر حفظ التقييم. حاول مرة أخرى."), true); }
        say($("#rd-status"), ""); closeDialog(rd); syncRating(rdBook, res.rating); syncPrompt(rdBook, "x", res.rating);
        sound.star(res.rating); toast(T("شكرًا! حُفظ تقييمك: {n} من ٥", { n: res.rating }), "success");
      });
    });
  }
  document.addEventListener("click", function (e) {
    var p = e.target.closest("[data-rate-prompt]");
    if (!p) return;
    if (!loggedIn) return needLogin();
    var h = p.closest("[data-book]"), card = p.closest(".book-body, .detail-body");
    var t = card && (card.querySelector("h3, h1") || {}).textContent;
    openRate(parseInt(h.dataset.book, 10), (t || "").trim(), null);
  });

  /* website satisfaction dialog (separate endpoint and table from book ratings) */
  var sd = $("#site-dialog"), sdValue = 0, SITE_LABELS = { 1: T("سيئ جدًا"), 2: T("ضعيف"), 3: T("مقبول"), 4: T("جيد"), 5: T("ممتاز") };
  function sdSet(n) { sdValue = n; pickStars($("#sd-stars"), "data-site-star", n); $("#sd-save").disabled = !n; $("#sd-label").textContent = n ? T("{n} من ٥ — {label}", { n: n, label: SITE_LABELS[n] }) : T("اختر تقييمًا"); }
  if (sd) {
    document.addEventListener("click", function (e) {
      if (!e.target.closest("[data-open-site-rating]")) return;
      sdSet(0); $("#sd-comment").value = ""; say($("#sd-status"), T("جارٍ التحميل…")); openDialog(sd);
      fetch("/api/site-rating", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (j) {
        say($("#sd-status"), "");
        if (j.ok && j.rating) { sdSet(j.rating); $("#sd-comment").value = j.comment || ""; say($("#sd-status"), T("هذا تقييمك الحالي، يمكنك تعديله.")); }
      }).catch(function () { say($("#sd-status"), ""); });
    });
    $("#sd-stars").addEventListener("click", function (e) { var b = e.target.closest("[data-site-star]"); if (b) { sdSet(parseInt(b.dataset.siteStar, 10)); sound.star(sdValue); } });
    arrowKeys($("#sd-stars"), "data-site-star", sdSet);
    $("#sd-close").addEventListener("click", function () { closeDialog(sd); });
    $("#sd-save").addEventListener("click", function () {
      var btn = this; if (!sdValue) return say($("#sd-status"), T("اختر تقييمًا من ١ إلى ٥ أولًا."), true);
      setBusy(btn, true); say($("#sd-status"), T("جارٍ الإرسال…"));
      api("/api/site-rating", { rating: sdValue, comment: $("#sd-comment").value }).then(function (res) {
        setBusy(btn, false);
        if (!res.ok) { sound.error(); return say($("#sd-status"), res.error || T("تعذّر إرسال التقييم. حاول مرة أخرى."), true); }
        closeDialog(sd); sound.success(); toast(res.updated ? T("تم تحديث تقييمك للموقع. شكرًا لك!") : T("شكرًا لتقييمك! وصلت ملاحظتك."), "success");
      });
    });
  }
  [rd, sd].forEach(function (d) { if (d) d.addEventListener("click", function (e) { if (e.target === d) closeDialog(d); }); });

  /* hover preview for star rows */
  $$(".rate").forEach(function (g) {
    g.addEventListener("mouseover", function (e) {
      var s = e.target.closest(".star"); if (!s) return; var n = +s.dataset.rate;
      $$(".star", g).forEach(function (x) { x.classList.toggle("hover", +x.dataset.rate <= n); });
    });
    g.addEventListener("mouseleave", function () { $$(".star", g).forEach(function (x) { x.classList.remove("hover"); }); });
  });

  /* ---------- goal picker: at most N goals ---------- */
  var form = $("#goal-form");
  if (form) {
    var max = parseInt(form.dataset.maxGoals, 10) || 3, hint = $("#goal-hint");
    var boxes = $$('input[name="goals"]', form);
    var update = function () {
      var n = boxes.filter(function (b) { return b.checked; }).length;
      hint.textContent = n === 0 ? T("اختر هدفًا واحدًا على الأقل، أو اضغط «اعرض التوصيات» لترى ترشيحات عامة.") : T("اخترت {n} من {max}", { n: n, max: max });
    };
    boxes.forEach(function (b) {
      b.addEventListener("change", function () {
        if (boxes.filter(function (x) { return x.checked; }).length > max) { b.checked = false; toast(T("الحد الأقصى {max} أهداف.", { max: max }), "error"); sound.error(); }
        update();
      });
    });
    update();
  }

  /* ---------- mobile nav ---------- */
  var nt = $("[data-nav-toggle]");
  if (nt) nt.addEventListener("click", function () {
    var open = $("#nav").classList.toggle("open"); nt.setAttribute("aria-expanded", open ? "true" : "false");
  });

  /* ---------- confirm dialogs for destructive forms ---------- */
  document.addEventListener("submit", function (e) {
    var msg = e.target.dataset && e.target.dataset.confirm;
    if (msg && !window.confirm(msg)) e.preventDefault();
  });

  /* ---------- live search suggestions ---------- */
  var box = $("[data-suggest]"), list = $("#suggest"), timer = null;
  if (box && list) {
    box.addEventListener("input", function () {
      clearTimeout(timer); var q = box.value.trim();
      if (q.length < 2) { list.hidden = true; return; }
      timer = setTimeout(function () {
        fetch("/api/search?q=" + encodeURIComponent(q), { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (j) {
          list.textContent = "";
          if (!j.ok || !j.results.length) { list.hidden = true; return; }
          j.results.forEach(function (b) {
            var li = document.createElement("li"), a = document.createElement("a");
            a.href = "/books/" + b.id; a.textContent = b.title + (b.authors ? " — " + b.authors : ""); li.appendChild(a); list.appendChild(li);
          });
          list.hidden = false;
        }).catch(function () { list.hidden = true; });
      }, 220);
    });
    document.addEventListener("click", function (e) { if (!e.target.closest("#suggest, [data-suggest]")) list.hidden = true; });
  }
})();
