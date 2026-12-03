(() => {
  "use strict";
  const allow = document.getElementById("allow-public-pixel");
  const deny = document.getElementById("deny-public-pixel");
  const status = document.getElementById("public-pixel-status");
  if (!allow || !deny || !status) return;
  let decided = false;
  function finish(message) {
    decided = true;
    allow.disabled = true;
    deny.disabled = true;
    status.textContent = message;
  }
  deny.addEventListener("click", () => {
    if (!decided) finish("Keine Werbemessung aktiviert.");
  });
  allow.addEventListener("click", () => {
    if (decided) return;
    if (location.pathname !== "/" || location.search || location.hash || document.querySelector("form") || window.fbq) {
      finish("Werbemessung nicht verfügbar.");
      return;
    }
    // Only the standard PageView on this separate public document. No booking
    // events, patient identifiers, matching parameters, or custom payloads.
    const referrer = document.referrer;
    if (referrer) {
      const previous = new URL(referrer);
      if (previous.pathname !== "/" || previous.search || previous.hash || previous.hostname === location.hostname) {
        finish("Werbemessung nicht verfügbar.");
        return;
      }
    }
    finish("Werbemessung für diese Seite zugelassen.");
    const fbq = function () {
      fbq.callMethod ? fbq.callMethod.apply(fbq, arguments) : fbq.queue.push(arguments);
    };
    fbq.push = fbq;
    fbq.loaded = true;
    fbq.version = "2.0";
    fbq.queue = [];
    window.fbq = fbq;
    window._fbq = fbq;
    fbq("set", "autoConfig", false, "478091121873863");
    fbq("init", "478091121873863");
    fbq("track", "PageView");
    const script = document.createElement("script");
    script.async = true;
    script.referrerPolicy = "no-referrer";
    script.src = "https://connect.facebook.net/en_US/fbevents.js";
    document.head.appendChild(script);
  });
})();
