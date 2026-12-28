const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const read = file => fs.readFileSync(path.join(__dirname, '../web', file), 'utf8');
const html = read('index.html').replace(/\r\n/g, '\n');
const section = (start, end) => html.slice(html.indexOf(start), html.indexOf(end, html.indexOf(start)));

test('Select, deselect and submit more than 15 catalog places plus a personal stop', async () => {
  const handlers = [];
  const form = {dest:'Казань', origin:'', adults:2, kids:0, days:7, picks:[], interests:[]};
  const ctx = vm.createContext({
    on: (_, fn) => handlers.push(fn), tfMsg: () => ({form}), state:{},
    document:{querySelectorAll: () => []}, render(){}, toast:assert.fail,
    routePhotoNorm:String, validMapLL:() => true
  });
  vm.runInContext(section('const MAX_SELECTED_PLACES=', 'function batchSwitch') +
    section("on('click',e=>{\n const b=e.target.closest('[data-make-place]", 'function viewNewTrip') +
    section('function tfPeople(', 'function tfText(') +
    section("on('click',async e=>{\n const btn=e.target.closest('[data-hy-action]", 'let livePlan='), ctx);
  const event = dataset => ({preventDefault(){}, stopImmediatePropagation(){},
    target:{closest:() => ({dataset, hasAttribute:() => false})}});
  const ids = Array.from({length:20}, (_, i) => String(i));
  const owner = {batch:[]};
  for (const id of ids) {
    handlers[0](event({makePlace:id}));
    ctx.toggleVisit(owner, {title:id, lat:55, lon:37});
  }
  assert.equal(owner.batch.length, ids.length);
  handlers[0](event({makePlace:'14'}));
  form.own = {role:'custom', title:'Встреча', duration:60};
  await handlers[1](event({hyAction:'save'}));
  assert.equal(form.extras.length, 1);
  assert.deepEqual([...ctx.tfBrief(form).place_ids], ids.filter(id => id !== '14'));
});

test('Guest handoff retains the selections from every day', () => {
  const guest = read('remanso-guest.js');
  const days = Array.from({length:4}, (_, d) => Array.from({length:6}, (_, i) => d+'-'+i));
  let params;
  const ctx = {form:{}, cities:{dest:'Казань', origin:''}, draft:{city:'Казань', edited:true, days},
    tripParams:() => ({}), open:p => {params=p}};
  vm.runInNewContext(guest.slice(guest.indexOf('form.onsubmit='), guest.indexOf("find('.gp-plan').onclick")), ctx);
  ctx.form.onsubmit({preventDefault(){}});
  assert.deepEqual(params.picks, days.flat());
});
