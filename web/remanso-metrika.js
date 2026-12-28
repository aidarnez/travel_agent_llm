// Yandex.Metrika counter for the public website and the web planner.
(() => {
  if (!['remanso.ru', 'www.remanso.ru'].includes(location.hostname)) return;
  if (document.documentElement.classList.contains('tg') || /tgWebAppData=/i.test(location.href)) return;
  if (window.remansoMetrikaPage) return;

  const id = 115716334;
  const src = 'https://mc.yandex.ru/metrika/tag.js?id=' + id;
  if (!window.ym) {
    window.ym = function () { (window.ym.a ||= []).push(arguments); };
    window.ym.l = Date.now();
  }
  if (!Array.from(document.scripts).some(script => script.src === src)) {
    const script = document.createElement('script');
    script.async = true;
    script.src = src;
    document.head.append(script);
  }

  // Retain campaign attribution, but omit trip IDs and arbitrary URL parameters.
  function reportUrl(address) {
    if (!address) return '';
    const url = new URL(address);
    if (url.origin !== location.origin) return url.origin;
    for (const key of [...url.searchParams.keys()]) {
      if (!/^(utm_(source|medium|campaign|content|term)|yclid|gclid)$/i.test(key)) url.searchParams.delete(key);
    }
    const trip = url.hash.match(/^#\/trips\/\d+\/(overview|plan|route|ideas|tickets|hotels)$/);
    if (trip) url.hash = '#/trips/' + trip[1];
    else if (!/^#(\/new|privacy|terms|cookies|sources|contacts)$/.test(url.hash)) url.hash = '';
    return url.href;
  }

  let previous = reportUrl(document.referrer);
  let lastRoute;
  window.ym(id, 'init', {
    ssr: true, webvisor: true, clickmap: true, ecommerce: 'dataLayer',
    referrer: previous, url: reportUrl(location.href), accurateTrackBounce: true,
    trackLinks: true, defer: true
  });
  // reflectPage also runs on ordinary redraws and browser back/forward.
  window.remansoMetrikaPage = (route, title) => {
    if (route === lastRoute) return;
    lastRoute = route;
    const url = reportUrl(location.href);
    // A blocked or failing analytics client must not interrupt planner rendering.
    try { window.ym(id, 'hit', url, { title, referer: previous }); } catch { return; }
    previous = url;
  };
  window.remansoMetrikaPage(location.hash, document.title.split(' · ')[0]);
})();
