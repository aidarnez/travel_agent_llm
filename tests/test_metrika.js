const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require.resolve('../web/remanso-metrika.js'), 'utf8');

function browser(url, telegram = false) {
  const scripts = [];
  const document = {
    scripts, title: 'Обзор · Москва · Remanso',
    referrer: 'https://remanso.ru/?plan=1#/trips/4711/ideas',
    documentElement: {classList: {contains: key => telegram && key === 'tg'}},
    createElement: () => ({}), head: {append: script => scripts.push(script)}
  };
  const ctx = vm.createContext({window: {}, location: new URL(url), document, URL});
  vm.runInContext(source, ctx);
  return ctx;
}

test('One loader, one initial page view and one hit per planner transition', () => {
  const ctx = browser('https://remanso.ru/?utm_source=mail&token=private#/trips/4711/overview');
  vm.runInContext(source, ctx);
  const {window, location, document} = ctx;
  assert.equal(document.scripts.length, 1);
  assert.equal(document.scripts[0].src, 'https://mc.yandex.ru/metrika/tag.js?id=115716334');
  const [init, first] = window.ym.a;
  assert.equal(init[0], 115716334);
  assert.equal(init[1], 'init');
  for (const flag of ['webvisor','clickmap','trackLinks','accurateTrackBounce','defer']) {
    assert.equal(init[2][flag], true);
  }
  assert.equal(first[2], 'https://remanso.ru/?utm_source=mail#/trips/overview');
  assert.equal(first[3].referer, 'https://remanso.ru/#/trips/ideas');
  for (const section of ['overview','route','route','overview']) {
    location.hash = '#/trips/4711/' + section;
    window.remansoMetrikaPage(location.hash, section);
  }
  const hits = Array.from(window.ym.a).filter(args => args[1] === 'hit');
  assert.deepEqual(hits.map(args => args[2].split('/').pop()), ['overview','route','overview']);
  assert.equal(hits[1][3].referer, first[2]);
  assert.doesNotMatch(JSON.stringify(window.ym.a), /4711|private|Москва/);
  window.ym = () => { throw Error('blocked'); };
  assert.doesNotThrow(() => window.remansoMetrikaPage('#/new', 'Новая поездка'));
});

test('No counter for development or Telegram Mini App sessions', () => {
  for (const ctx of [
    browser('http://localhost:3000/'), browser('https://remanso.ru/#tgWebAppData=secret'),
    browser('https://remanso.ru/?tgWebAppData=secret'), browser('https://remanso.ru/', true)
  ]) {
    assert.equal(ctx.document.scripts.length, 0);
    assert.equal(ctx.window.ym, undefined);
  }
});

test('Webvisor masks the planner and login by default, with no Telegram tokens in links', () => {
  const html = fs.readFileSync(require.resolve('../web/index.html'), 'utf8');
  assert.match(html, /<body class="ym-hide-content">/);
  assert.doesNotMatch(html, /href="\$\{esc\([LT]\.url\)/);
  for (const file of ['index.html','legal.html']) {
    const page = fs.readFileSync(require.resolve('../web/' + file), 'utf8');
    assert.equal(page.match(/src="\/remanso-metrika\.js/g).length, 1);
    assert.doesNotMatch(page, /<noscript>.*mc\.yandex\.ru\/watch\//);
  }
});
