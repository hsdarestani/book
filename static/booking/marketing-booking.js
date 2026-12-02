(() => {
  'use strict';
  // Fragment avoids including a pseudonymous token in web server request URLs.
  const hash = new URLSearchParams(location.hash.slice(1));
  let token = hash.get('ae_analytics');
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(token || '')) return;
  hash.delete('ae_analytics');
  history.replaceState(null, '', location.pathname + location.search + (hash.size ? '#' + hash : ''));
  const send = (event, value) => fetch('/api/marketing/event/', {
    method:'POST', credentials:'omit', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({token,event,value}), keepalive:true
  }).then(r => r.ok).catch(() => false);
  const started = send('booking_start');
  window.AestheticAnalytics = {
    token: () => token,
    step: value => { if (token) started.then(ok => { if (ok && token) send('booking_step', value); }); }
  };
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = 'Analyse-Einwilligung widerrufen';
  button.style.cssText = 'display:block;margin:16px auto;padding:10px;background:transparent;border:1px solid #999;border-radius:6px;color:inherit';
  button.addEventListener('click', async () => {
    const old = token;
    token = null;
    const ok = await fetch('/api/marketing/event/', {method:'POST',credentials:'omit',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:old,event:'revoke'}),keepalive:true}).then(r=>r.ok).catch(()=>false);
    button.textContent = ok ? 'Analyse widerrufen' : 'Analyse beendet; Löschung nicht bestätigt';
    button.disabled = true;
  });
  document.querySelector('.booking-shell')?.append(button);
})();