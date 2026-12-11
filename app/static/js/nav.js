/* Navigation helpers: smart Back links and an unsaved-changes warning. No business logic. */
(function () {
  "use strict";

  // Back: return to the exact page the user came from (keeps filters, pagination, selected
  // contributor) when it is the parent page; otherwise use the fixed parent URL.
  document.querySelectorAll("a[data-back]").forEach(function (a) {
    try {
      if (!document.referrer) return;
      var ref = new URL(document.referrer);
      var parent = new URL(a.href, location.href);
      if (ref.origin === location.origin && ref.pathname === parent.pathname &&
          ref.href.split("#")[0] !== location.href.split("#")[0]) {
        a.href = ref.href;
      }
    } catch (e) { /* keep the default parent URL */ }
  });

  // Unsaved changes: any edit inside a POST form (except forms marked data-no-warn) arms a
  // browser confirmation when leaving the page. Submitting the form disarms it.
  var dirty = false;
  function watched(el) {
    if (!el || !el.closest) return false;
    var f = el.closest("form");
    if (!f || (f.getAttribute("method") || "get").toLowerCase() !== "post" || f.hasAttribute("data-no-warn")) return false;
    if (el.type === "hidden" || el.hasAttribute("data-no-warn") || el.name === "csrf_token") return false;
    return true;
  }
  function mark(e) { if (e.isTrusted && watched(e.target)) dirty = true; }
  document.addEventListener("input", mark, true);
  document.addEventListener("change", mark, true);
  document.addEventListener("submit", function (e) {
    setTimeout(function () { if (!e.defaultPrevented) dirty = false; }, 0);
  }, true);
  window.addEventListener("beforeunload", function (e) {
    if (!dirty) return;
    e.preventDefault();
    e.returnValue = "";
  });
  window.spidqahMarkClean = function () { dirty = false; };
})();
