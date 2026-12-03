(() => {
  'use strict';

  const bookingUrl = 'https://book.a-esthetic.de/';
  if (`${location.origin}${location.pathname}` !== bookingUrl) return;

  const consent = document.getElementById('booking-meta-consent');
  const initialStep = document.querySelector('.step[data-step="1"]');
  if (!consent || !initialStep?.classList.contains('is-active')) return;

  const actions = consent.querySelector('[data-meta-consent-actions]');
  const status = consent.querySelector('[data-meta-consent-status]');
  let decided = false;

  function recordChoice(message) {
    decided = true;
    actions.hidden = true;
    status.textContent = message;
    consent.querySelector('summary').focus();
  }

  const stepObserver = new MutationObserver(() => {
    if (initialStep.classList.contains('is-active')) return;
    consent.hidden = true;
    stepObserver.disconnect();
  });
  stepObserver.observe(initialStep, { attributes: true, attributeFilter: ['class'] });

  consent.querySelector('[data-meta-decline]').addEventListener('click', () => {
    if (decided) return;
    recordChoice('Werbemessung abgelehnt.');
  });
  consent.querySelector('[data-meta-allow]').addEventListener('click', () => {
    if (decided || consent.hidden || !initialStep.classList.contains('is-active')) return;
    recordChoice('Werbemessung für diesen Seitenaufruf erlaubt.');

    // The image pixel endpoint needs no Meta script, so automatic matching and event collection cannot run.
    const pixel = new URL('https://www.facebook.com/tr');
    pixel.search = new URLSearchParams({ id: '478091121873863', ev: 'PageView', dl: bookingUrl });
    fetch(pixel, {
      mode: 'no-cors',
      credentials: 'omit',
      referrerPolicy: 'no-referrer',
      redirect: 'error',
      cache: 'no-store',
    }).catch(() => {});
  });

  consent.hidden = false;
})();
