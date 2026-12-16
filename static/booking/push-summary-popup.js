(() => {
  'use strict';
  // This asset is only injected into authenticated native SSO management pages.
  const endpoint = '/verwaltung/api/push-summaries/';
  let csrfToken = '', loading = false, saving = false;
  let overlay = null, displayedId = null, revision = 0;
  function clear() { overlay?.remove(); overlay = null; displayedId = null; }
  function node(tag, value) { const el = document.createElement(tag); if (value) el.textContent = value; return el; }
  function show(batch) {
    if (!batch) { clear(); return; }
    if (displayedId === batch.id) return;
    clear();
    displayedId = batch.id;
    const notices = batch.notifications;
    overlay = node('div');
    overlay.setAttribute('role','dialog'); overlay.setAttribute('aria-modal','true');
    overlay.setAttribute('aria-label','Neue Benachrichtigungen');
    overlay.style.cssText = 'position:fixed;inset:0;z-index:2147483001;background:#29261f99;display:grid;place-items:center;padding:20px;';
    const panel = node('section');
    panel.style.cssText = 'box-sizing:border-box;width:100%;max-width:460px;max-height:78dvh;overflow:auto;background:#fff;color:#29261f;border-radius:20px;padding:20px;box-shadow:0 16px 48px #0004;font:15px system-ui;';
    panel.append(node('h2','Neue Benachrichtigungen'),node('p',notices.length+' Ereignisse im Überblick'));
    notices.forEach(item => {
      const row = node('article'); row.style.cssText='padding:12px 0;border-top:1px solid #e8dfd3;';
      const body = node('p',item.body); body.style.cssText='white-space:pre-wrap;overflow-wrap:anywhere;margin:5px 0;';
      row.append(node('strong',item.title),body,node('small',new Date(item.created_at).toLocaleString('de-DE',{timeZone:'Europe/Berlin'})));
      panel.append(row);
    });
    const error = node('p'); error.setAttribute('role','alert'); panel.append(error);
    const close = node('button','Schließen'); close.type='button';
    close.style.cssText='width:100%;border:0;border-radius:12px;background:#29261f;color:white;padding:13px;font-weight:650;';
    close.onclick = async () => {
      if (saving) return;
      const ids = [batch.id];
      revision++;
      saving = true;
      close.disabled = true;
      try {
        const response = await fetch(endpoint,{method:'POST',cache:'no-store',credentials:'same-origin',headers:{'X-CSRFToken':csrfToken,'Content-Type':'application/json'},body:JSON.stringify({ids})});
        if (!response.ok) throw Error('failed');
        clear();
      } catch (_) { error.textContent='Bitte erneut versuchen.'; }
      finally { saving=false; close.disabled=false; void sync(); }
    };
    panel.append(close); overlay.append(panel); document.body.append(overlay);
  }
  async function sync() {
    if (loading || saving || document.hidden) return;
    const requestedRevision = revision;
    loading=true;
    try {
      const response=await fetch(endpoint,{cache:'no-store',credentials:'same-origin',headers:{Accept:'application/json'}});
      if (!response.ok) { if ([401,403].includes(response.status)) clear(); return; }
      const data=await response.json();
      if (requestedRevision === revision && Array.isArray(data.batches)) {
        csrfToken = String(data.csrf_token || '');
        show(data.batches[0]);
      }
    } catch (_) {} finally {
      loading = false;
      if (requestedRevision !== revision) void sync();
    }
  }
  ['focus','pageshow','aplus-push-summary-refresh'].forEach(event=>window.addEventListener(event,sync));
  document.addEventListener('visibilitychange',sync);
  window.Capacitor?.Plugins?.App?.addListener?.('appStateChange', state=>{if(state.isActive) void sync();});
  void sync();
})();
