const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(require.resolve('../web/index.html'), 'utf8');

test('MVP only offers text chat and real booking actions', () => {
  assert.doesNotMatch(html, /SpeechRecognition|voiceStart|voiceDemo|Голосовой ввод|micbtn|scanReceipt|qrSVG|tableForm|bookForm|data-mc\b|\/multicity|Несколько городов|Добавить города/i);
  assert.match(html, /id="msgInput"/);
  assert.doesNotMatch(html, /data-pl-web|webQuery/);
  assert.match(html, /resize-agent/);
  assert.match(html, /viewBookReal\(t,key\)/);
});

test('Both trip forms accept a single city, including hyphenated names', () => {
  const scope = {TF_CITIES:['Москва','Санкт-Петербург']};
  vm.createContext(scope);
  vm.runInContext(html.slice(html.indexOf('const TF_PLACES='),html.indexOf('const TF_CITY_CONTEXT=')),scope);
  for (const name of ['Нижний Новгород','Санкт-Петербург','Ростов-на-Дону']) assert.equal(scope.tfCityInvalid(name),false);
  for (const name of ['Москва → Тула','Москва и Тула','Казань — Сочи','Россия','Карелия']) assert.equal(scope.tfCityInvalid(name),true);
  assert.match(html,/tfCityInvalid\(body\.destination\)/);
  assert.match(html,/tfCityInvalid\(f\.dest\)/);
});
