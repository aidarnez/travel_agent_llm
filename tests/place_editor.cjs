/* Offline browser contract test. Use the actual editor, stub the app shell and HTTP boundary. */
const fs = require('node:fs'), path = require('node:path');
const assert = require('node:assert/strict');
const {chromium} = require('playwright');
const source = fs.readFileSync(path.join(__dirname,'../web/index.html'),'utf8');
const fixture = source.slice(0,source.lastIndexOf('const start=()=>')) + String.raw`
const trip={api:true,apiId:73,key:'x1',destination:'Москва',days:2,noDates:true,scheduleRevision:'v3',
  plan:[{stops:[{apiId:13,name:'Красная площадь',ll:[55.75,37.62],kind:'place'},
    {apiId:14,name:'Третьяковская галерея',ll:[55.74,37.62],kind:'place'}]},{stops:[]}],
  schedule:{days:[{day:1,events:[{start:600,end:660,duration:60,visit_id:13},{start:840,end:960,duration:120,visit_id:14}],unscheduled:[]}]}};
Object.assign(state,{trip,chats:[{id:1,apiId:73,trip}],chatId:1,tab:'trip'});
const first={title:'Кафе Пушкинъ',category:'food',lat:55.76,lon:37.60,address:'Тверской бульвар, 26А'};
const second={...first,lat:55.79,address:'Другая улица, 4'};
window.saved=[]; window.requests=[];
api=async (url,{body}={})=>{
  requests.push({url,body});
  if(url.endsWith('/recognize-place'))return {name:'Музей'};
  if(url.includes('/editor-places'))return [first,{...first,title:'Парк Горького',category:'park'}];
  if(url.endsWith('/place-assistant')){
    if(body.locate){
      if(body.query==='Встреча')return {places:[],center:[55.75,37.61]};
      if(body.query==='сбой')throw Error('offline');
      if(body.query==='филиалы')return {places:[first,second]};
      if(body.query==='медленно')await new Promise(r=>setTimeout(r,350));
      return {places:[first],auto_select:true};
    }
    if(body.query==='slow')await new Promise(r=>setTimeout(r,350));
    if(body.query==='none')return {places:[],reply:'Уточните адрес'};
    if(body.query==='duplicate')return {places:[{title:'Красная площадь',lat:55.75,lon:37.62}],auto_add:true};
    return body.query==='Кафе Пушкинъ'?{places:[first,second]}:{places:[first],auto_add:true};
  }
  if(url.endsWith('/visit-preview')){
    if(window.full)return {events:[],unscheduled:[-1],suggestion:null};
    if(window.lost)return {events:[{visit_id:-1,start:690,end:750}],unscheduled:[13],suggestion:null};
    return {events:[{visit_id:-1,start:690,end:750},{visit_id:13,start:600},{visit_id:14,start:840}],unscheduled:[],
      suggestion:{start:'11:30',end:'12:30',travel_min:20,lost:0,before_item_id:14,slot_start:'11:30',preferred_time:'11:30'}};
  }
  if(url.endsWith('/workspace-item')){saved.push(body);return trip}
  throw Error(url);
};
wsReplace=()=>{};
render=()=>{
  document.documentElement.classList.toggle('desk',isDesk());
  $('#main').innerHTML=state.sheet?routeEditorSheet(state.sheet,trip):'';
  if($('#reForm .rp-selection'))placementForecast(state.sheet,trip);
};
window.openEditor=()=>reOpen('new');
openEditor();
})();
</script></body></html>`;
(async()=>{
  const browser=await chromium.launch({channel:process.env.BROWSER_CHANNEL||'msedge',headless:true});
  try{
    for(const width of [1220,390,320]){
      const page=await browser.newPage({viewport:{width,height:width>600?885:844}});
      const errors=[];
      page.on('pageerror',e=>{errors.push(e.message);console.error(e.stack)});
      page.setDefaultTimeout(4000);
      await page.addInitScript(()=>{window.RemansoPlanner={themes:{}};window.RemansoGuest=()=>({})});
      await page.route('**/*',route=>{
        const url=new URL(route.request().url()),name=path.basename(url.pathname);
        if(url.pathname==='/')return route.fulfill({contentType:'text/html',body:fixture});
        if(['remanso-planner.css','journey.css','wayfinding.css'].includes(name)){
          const file=path.join(process.env.TEST_CSS||path.resolve(__dirname,'../web'),name);
          if(fs.existsSync(file))return route.fulfill({path:file});
        }
        return route.fulfill({body:'',contentType:name.endsWith('css')?'text/css':'text/javascript'});
      });
      await page.goto('http://127.0.0.1/');
      const query=page.locator('#agent-query');
      const search=async q=>{await query.fill(q);await page.locator('[data-agent-places]').click()};
      const open=()=>page.evaluate(()=>openEditor());
      const snap=async label=>{if(process.env.TEST_CSS)await page.screenshot({path:path.join(process.env.TEST_CSS,label+width+'.png')})};
      await query.waitFor();
      await snap('entry');
      assert(await page.locator('#reForm').evaluate(el=>el.scrollWidth<=el.clientWidth+1));
      await search('Кафе Пушкинъ');
      await page.locator('[data-agent-add]').last().waitFor();
      await snap('branches');
      assert.equal(await page.evaluate(()=>saved.length),0);
      await page.locator('[data-agent-add]').last().click();
      await page.waitForFunction(()=>saved.length===1);
      const body=await page.evaluate(()=>saved[0]);
      assert.equal(body.lat,55.79);assert.equal(body.day,1);assert.equal(body.before_item_id,14);
      assert.equal(body.expected_revision,'v3');assert.equal(body.address,'Другая улица, 4');
      await open();await page.selectOption('[name=day]','1');
      await query.fill('кафе у отеля');await query.press('Enter');
      await page.waitForFunction(()=>saved.length===2);
      assert.equal(await page.evaluate(()=>saved[1].day),2);
      await open();await search('duplicate');
      await page.getByText('Уже в маршруте',{exact:true}).waitFor();
      await page.locator('[data-new-search]').click();
      assert.equal(await query.inputValue(),'');
      await search('none');await page.getByText('Уточните адрес').waitFor();
      await search('slow');await query.fill('новый запрос');await page.waitForTimeout(600);
      assert.equal(await page.evaluate(()=>state.sheet.candidate),null);
      await search('slow');await page.selectOption('[name=day]','0');await page.waitForTimeout(600);
      assert.equal(await page.evaluate(()=>saved.length),2);
      await page.locator('[data-agent-image]').setInputFiles({name:'test.jpg',mimeType:'image/jpeg',buffer:Buffer.from('fixture')});
      await page.getByText('Проверьте найденное место').waitFor();
      assert.equal(await page.evaluate(()=>saved.length),2);
      await open();
      await page.evaluate(()=>window.full=true);await search('нет места');
      await page.getByText('Добавить без времени').waitFor();
      await page.evaluate(()=>{state.day=0;window.full=false;window.lost=true});await open();await search('плотный день');
      await page.getByText('Без времени останется',{exact:false}).waitFor({state:'attached'});
      assert.equal(await page.evaluate(()=>saved.length),2);
      await page.evaluate(()=>window.lost=false);
      await open();await page.locator('[data-slot="1"]').click();
      await search('https://maps.google.com/?q=55.76,37.6');
      await page.waitForFunction(()=>saved.length===3);
      assert.equal(await page.evaluate(()=>saved[2].before_item_id),14);
      assert(!await page.evaluate(()=>requests.some(r=>r.url.includes('q=https'))));
      await open();await search('none');await page.getByText('Уточните адрес').waitFor();
      await page.locator('#reForm .rp-create').click();
      assert.equal(await page.inputValue('#reForm [name=title]'),'none');
      await page.fill('#reForm [name=title]','Встреча');
      await page.click('#reForm .rp-coords summary');
      await page.fill('#reForm [name=lat]','55.79');
      await page.click('#reForm [data-re-action=done]');
      await page.getByText('Нажмите на карту или проверьте координаты').waitFor();
      await page.fill('#reForm [name=lat]','');
      await page.click('#reForm [data-re-action=done]');
      await page.getByText('Не удалось найти точку',{exact:true}).waitFor();
      await snap('no-pin');
      await page.click('#reForm [data-re-action=skip-point]');
      await page.click('#reForm [data-minutes="30"]');
      await page.click('#reForm [type=submit]');
      await page.waitForFunction(()=>saved.length===4);
      const manual=await page.evaluate(()=>saved[3]);
      assert.equal(manual.title,'Встреча');
      assert(manual.without_point&&manual.protect_schedule&&manual.duration_min===30);
      const own=async(title,address='')=>{
        await open();await page.click('#reForm .rp-create');
        await page.fill('#reForm [name=title]',title);
        if(address)await page.fill('#reForm [name=address]',address);
        await page.fill('#reForm [name=description]','Своя заметка');
        await snap('custom');
        await page.click('#reForm [data-re-action=done]');
      };
      const commit=async count=>{
        await page.click('#reForm [type=submit]');
        await page.waitForFunction(n=>saved.length===n,count);
        return page.evaluate(()=>saved.at(-1));
      };
      await own('Свой ужин','Тверской бульвар, д. 26А');
      await page.getByText('Агент нашёл точку',{exact:false}).waitFor();
      await page.waitForSelector('#reForm [type=submit]:enabled');
      await snap('found');
      assert.equal(await page.evaluate(()=>requests.filter(r=>r.body?.locate).at(-1).body.address),'Тверской бульвар, д. 26А');
      assert.equal(await page.evaluate(()=>requests.filter(r=>r.url.endsWith('visit-preview')).at(-1)?.body.lat),55.76);
      const located=await commit(5);
      assert.equal(located.title,'Свой ужин');
      assert.equal(located.address,'Тверской бульвар, д. 26А');
      assert.equal(located.description,'Своя заметка');
      assert.equal(located.category,'activity');
      assert.equal(located.located_by_agent,true);
      assert.equal(located.lat,55.76);assert.equal(located.lon,37.6);
      await own('филиалы');
      await page.locator('[data-re-action=choose-point]').last().waitFor();
      await snap('branches-manual');
      await page.locator('[data-re-action=choose-point]').last().click();
      assert.equal((await commit(6)).lat,55.79);
      const pin=()=>page.evaluate(()=>document.dispatchEvent(new CustomEvent('remanso:pick-point',{detail:{lat:55.72,lon:37.5}})));
      await own('сбой');
      await page.getByText('Поиск координат сейчас недоступен').waitFor();
      await pin();await page.click('[data-re-action=done]');
      assert.equal((await commit(7)).lat,55.72);
      await own('медленно');await pin();await page.waitForTimeout(430);
      await page.click('[data-re-action=done]');
      assert.equal((await commit(8)).lat,55.72);
      await own('медленно');
      await page.fill('#reForm [name=address]','Новый адрес');
      await page.waitForTimeout(430);
      assert.equal(await page.inputValue('#reForm [name=lat]'),'');
      await page.click('[data-re-action=skip-point]');
      assert.equal((await commit(9)).without_point,true);
      await own('Кафе Пушкинъ');
      await page.click('[data-re-action=pin]');
      assert.equal(await page.inputValue('#reForm [name=lat]'),'55.76');
      await page.fill('#reForm [name=title]','Новый объект');
      assert.equal(await page.inputValue('#reForm [name=address]'),'');
      assert.equal(await page.inputValue('#reForm [name=lat]'),'');
      await page.fill('#reForm [name=address]','Другой адрес, 2');
      await page.click('[data-re-action=done]');
      await page.click('[data-re-action=pin]');
      await page.fill('#reForm [name=address]','Другой адрес, 3');
      assert.equal(await page.inputValue('#reForm [name=lat]'),'');
      assert.deepEqual(errors,[]);
      console.log(width,'ok');
      await page.close();
    }
  }finally{await browser.close()}
})().catch(err=>{console.error(err);process.exitCode=1});
