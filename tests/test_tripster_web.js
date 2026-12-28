const test = require('node:test');
const assert = require('node:assert/strict');
require('../web/remanso-tripster.js');

test('The Ideas preview embeds city excursions immediately without a search form', () => {
  const ui = RemansoTripster.create({
    on: () => {},
    request: () => assert.fail('Preview needs no API request'),
    draw: () => {},
    esc: String,
  });
  const html = ui.markup('preview',[{city:'Казань',start_date:'2027-01-01'}],'preview');
  assert.match(html,/tripster-preview/);
  assert.match(html,/data-ts-widget="\/tripster-widget\.html\?v=list2#/);
  assert.match(html,/num=3\b/);
  assert.doesNotMatch(html,/data-ts-form|data-ts-action="toggle"|start_date/);
});

test('The Excursions tab loads a dozen suggestions without a search form', async t => {
  const originalDocument = globalThis.document;
  globalThis.document = {getElementById: () => ({})};
  t.after(() => { globalThis.document = originalDocument; });
  const ui = RemansoTripster.create({
    on: () => {},
    request: async () => ({status:'disabled'}),
    draw: () => {},
    esc: String,
  });
  const options = [{city:'Казань',country:'Россия'}];
  const pending = ui.markup('excursions',options,'expanded');
  assert.doesNotMatch(pending,/data-ts-form/);
  await new Promise(setImmediate);
  const html = ui.markup('excursions',options,'expanded');
  assert.match(html,/data-ts-widget="[^"]*num=12\b/);
  assert.doesNotMatch(html,/data-ts-form|Что ищете|>Найти</);
});

test('Tripster uses the widget without API access and sends city and keyword to it', async t => {
  const oldDocument = globalThis.document;
  globalThis.document = {getElementById: () => ({focus() {}})};
  t.after(() => { globalThis.document = oldDocument; });
  const handlers = {};
  let requests = 0;
  const ui = RemansoTripster.create({
    on: (type,handler) => { handlers[type] = handler; },
    request: async () => { requests++; return {status:'disabled'}; },
    draw: () => {},
    esc: String,
  });
  const scope = 'city-fixture';
  const options = [
    {city:'Калининград',country:'Россия',start_date:'2027-01-01',travelers:3},
  ];
  const panel = {dataset:{tsPanel:scope}};
  const target = {closest: () => panel};
  assert.doesNotMatch(ui.markup(scope,options),/data-ts-widget/);
  handlers.click({target:{closest: () => ({
    dataset:{tsAction:'toggle'},closest:target.closest,
  })}});
  await new Promise(setImmediate);

  handlers.input({target:{...target,name:'query',value:'Куршская коса'}});
  handlers.submit({target:{...target,matches:()=>true},preventDefault() {}});
  const html = ui.markup(scope,options);
  const source = html.match(/data-ts-widget="([^"]+)"/)[1];
  const url = new URL(source,'https://remanso.test');
  const params = new URLSearchParams(url.hash.slice(1));
  assert.equal(url.pathname,'/tripster-widget.html');
  assert.equal(params.get('city'),'Калининград');
  assert.equal(params.get('country'),'Россия');
  assert.equal(params.get('q'),'Куршская коса');
  assert.equal(params.has('start_date'),false);
  assert.equal(params.has('travelers'),false);
  assert.doesNotMatch(html,/На даты поездки|>Формат</);
  assert.equal(requests,1);
});
