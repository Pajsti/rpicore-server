/* RPIcore language switch (cs / en).
   The UI is written in Czech. In English mode every text that appears on the page is translated with
   the dictionary in window.I18N_EN (i18n/en.json, shared with the Android apps): whole-text match first,
   then a few number patterns, then known phrases inside the text. Elements with translate="no" (song
   titles, file names, logs…) are left alone. Switching the language reloads the page. */
(function () {
  var KEY = 'rpicore-lang';
  function pick() {
    try { var v = localStorage.getItem(KEY); if (v === 'cs' || v === 'en') return v; } catch (e) {}
    var n = (navigator.language || '').toLowerCase();
    return n.indexOf('cs') === 0 || n.indexOf('sk') === 0 ? 'cs' : 'en';
  }
  var LANG = pick();
  window.RPI_LANG = LANG;
  window.RPI_LOC = LANG === 'en' ? 'en-GB' : 'cs-CZ';
  document.documentElement.lang = LANG;
  window.setLang = function (l) { try { localStorage.setItem(KEY, l); } catch (e) {} location.reload(); };
  window.toggleLang = function () { window.setLang(LANG === 'en' ? 'cs' : 'en'); };
  function labelButtons() {
    var bs = document.querySelectorAll('.lang-sw');
    for (var i = 0; i < bs.length; i++) {
      bs[i].textContent = LANG === 'en' ? 'EN' : 'CZ';
      if (!bs[i].onclick) bs[i].addEventListener('click', window.toggleLang);
    }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', labelButtons); else labelButtons();
  if (LANG !== 'en') { window.tr = function (s) { return s; }; return; }

  var src = window.I18N_EN || {}, map = new Map(), keys = [];
  Object.keys(src).forEach(function (k) {
    var lk = k.toLowerCase(); map.set(lk, src[k]);
    if (k.length >= 4 || k.indexOf(' ') >= 0) keys.push(lk);
  });
  keys.sort(function (a, b) { return b.length - a.length; });
  var esc = function (s) { return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); };
  var RE = keys.length ? new RegExp('(?<![\\p{L}\\p{N}])(' + keys.map(esc).join('|') + ')(?![\\p{L}\\p{N}])', 'giu') : null;
  var PAT = [
    [/před (\d+) (s|min|h|d)\b/giu, '$1 $2 ago'],
    [/(?<!\p{L})za (\d+) (s|min|h|d)\b/giu, 'in $1 $2'],
    [/Cyklus (\d+) z (\d+)/gu, 'Cycle $1 of $2'],
    [/(?<!\p{L})[dD]en (\d+) z (\d+)/gu, 'day $1 of $2'],
    [/(?<!\p{L})Den (\d+)(?!\p{L})/gu, 'Day $1'],
    [/(\d+) (skladeb|skladby|skladba|skl\.)(?!\p{L})/gu, function (m, n) { return n + (n === '1' ? ' track' : ' tracks'); }],
  ];
  function cap(srcTxt, t) {
    if (!t || !srcTxt) return t;
    var c0 = srcTxt[0], up = c0 !== c0.toLowerCase();
    if (up && t[0] !== t[0].toUpperCase()) return t[0].toUpperCase() + t.slice(1);
    if (!up && t[0] !== t[0].toLowerCase() && (t.length < 2 || t[1] === t[1].toLowerCase())) return t[0].toLowerCase() + t.slice(1);
    return t;
  }
  var cache = new Map();
  function TR(s) {
    if (!s || !/\p{L}/u.test(s)) return s;
    var c = cache.get(s); if (c !== undefined) return c;
    var core = s.trim(), lead = s.slice(0, s.indexOf(core)), trail = s.slice(lead.length + core.length), out;
    var ex = map.get(core.toLowerCase());
    if (ex !== undefined) out = cap(core, ex);
    else {
      out = core;
      PAT.forEach(function (p) { out = out.replace(p[0], p[1]); });
      if (RE) out = out.replace(RE, function (m) { var v = map.get(m.toLowerCase()); return v === undefined ? m : cap(m, v); });
    }
    out = lead + out + trail;
    if (cache.size < 6000) cache.set(s, out);
    return out;
  }
  window.tr = TR;
  var oc = window.confirm, oa = window.alert, op = window.prompt;
  window.confirm = function (m) { return oc.call(window, TR(String(m))); };
  window.alert = function (m) { return oa.call(window, TR(String(m))); };
  window.prompt = function (m, d) { return op.call(window, TR(String(m)), d); };

  var ATTRS = ['placeholder', 'title', 'aria-label', 'alt'], SKIP = /^(SCRIPT|STYLE|TEXTAREA|PRE|CODE)$/;
  var seen = new WeakMap();
  function trEl(el) {
    for (var i = 0; i < ATTRS.length; i++) {
      var v = el.getAttribute(ATTRS[i]);
      if (v) { var t = TR(v); if (t !== v) el.setAttribute(ATTRS[i], t); }
    }
  }
  function trText(n) {
    var v = n.nodeValue; if (seen.get(n) === v) return;
    var t = TR(v); if (t !== v) n.nodeValue = t; seen.set(n, t);
  }
  function blocked(el) {
    for (; el && el.nodeType === 1; el = el.parentElement) {
      if (SKIP.test(el.tagName) || el.getAttribute('translate') === 'no' || el.isContentEditable) return true;
    }
    return false;
  }
  function walk(root) {
    if (root.nodeType === 3) { if (!blocked(root.parentElement)) trText(root); return; }
    if (root.nodeType !== 1 || blocked(root)) return;
    trEl(root);
    var w = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, {
      acceptNode: function (n) {
        if (n.nodeType === 1) {
          if (SKIP.test(n.tagName) || n.getAttribute('translate') === 'no') return NodeFilter.FILTER_REJECT;
          trEl(n); return NodeFilter.FILTER_SKIP;
        }
        return NodeFilter.FILTER_ACCEPT;
      }
    });
    var n; while ((n = w.nextNode())) trText(n);
  }
  var mo = new MutationObserver(function (ms) {
    ms.forEach(function (m) {
      if (m.type === 'characterData') walk(m.target);
      else if (m.type === 'attributes') { if (!blocked(m.target)) trEl(m.target); }
      else m.addedNodes.forEach(walk);
    });
  });
  function start() {
    walk(document.body);
    document.title = TR(document.title);
    mo.observe(document.body, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ATTRS });
  }
  if (document.body) start(); else document.addEventListener('DOMContentLoaded', start);
})();
