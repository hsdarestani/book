(() => {
  'use strict';

  const bookingUrl = 'https://book.a-esthetic.de/';
  if (`${location.origin}${location.pathname}` !== bookingUrl) return;

  // فقط یک‌بار ارسال شود
  let sent = false;

  function sendPageView() {
    if (sent) return;
    sent = true;

    const pixel = new URL('https://www.facebook.com/tr');
    pixel.search = new URLSearchParams({
      id: '478091121873863',
      ev: 'PageView',
      dl: bookingUrl
    });

    fetch(pixel, {
      mode: 'no-cors',
      credentials: 'omit',
      referrerPolicy: 'no-referrer',
      cache: 'no-store',
    }).catch(() => {});
  }

  // بلافاصله ارسال کن
  sendPageView();
})();
