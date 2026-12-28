// The public planner fetches a city's catalog only. The draft lives in this tab until Save.
window.RemansoGuest = function({esc, logoSVG, pageIcon, tfAC, mapView, exKm, attractionPhoto, apiBase, beginGuest, resume}){
 const storage='remanso_guest_v1';
 const date=(offset=0,from=new Date())=>{
   const d=new Date(from);d.setDate(d.getDate()+offset);
   return [d.getFullYear(),String(d.getMonth()+1).padStart(2,'0'),String(d.getDate()).padStart(2,'0')].join('-');
 };
 const uuid=()=>crypto.randomUUID();
 let draft, root, places=[], day=0, ideas=false, loading=false, seq=0, search='', opening=false;
 try{draft=JSON.parse(sessionStorage.getItem(storage))}catch{}
 const store=()=>{try{sessionStorage.setItem(storage,JSON.stringify(draft))}catch{}};
 const clear=()=>{try{sessionStorage.removeItem(storage)}catch{} draft=null};
 const find=s=>root.querySelector(s);
 const info=msg=>{find('[role=status].gp-info').textContent=msg};
 const link=(id,text)=>`<a target="_blank" rel="noopener" href="/legal.html#${id}">${text}</a>`;
 function html(){
  return `<div class="gp">
   <header class="ym-show-content"><div class="gp-wrap"><div class="gp-brand">${logoSVG()}Remanso</div>
   <button type="button" class="theme-toggle" data-theme-toggle></button><button class="gp-line" data-act="lgOpen">Войти</button></div></header>
   <main class="gp-wrap">
    <section class="gp-hero ym-show-content">
     <div class="gp-pitch">
      <span class="gp-kicker">Remanso · ИИ-планировщик путешествий</span>
      <h1>Поездка, в которой <span>всё сходится</span></h1>
      <p>Найдите билеты и отель, выберите места. Remanso соберёт всё в один маршрут, рассчитает дорогу и составит план на каждый день поездки.</p>
      <div class="gp-links"><a href="#gp-start">Спланировать поездку ↓</a>${resume()?'<a href="?plan=1#/new">Продолжить поездку →</a>':''}</div>
     </div>
     <div class="gp-scene" aria-label="Пример дня в Санкт-Петербурге">
      <div class="gp-cover"></div><div class="gp-story"><span>Санкт-Петербург · Пример дня</span>
       <strong>${pageIcon('rail')}<time>08:30</time> Прибытие на вокзал</strong>
       <strong>${pageIcon('hotels')}<time>09:15</time> Оставить вещи в отеле</strong>
       <strong>${pageIcon('map')}<time>10:00</time> Дворцовая площадь</strong>
      </div>
     </div>
    </section>
    <div id="gp-start" class="ym-show-content"><h2>Куда отправимся?</h2><p>Выбирайте места, билеты и отель без регистрации. Войдите, когда захотите сохранить поездку.</p></div>
    <form class="gp-form" data-guest-cities>
     <div class="gp-city" data-city-slot="origin">${cityField('origin')}</div>
     <div class="gp-city" data-city-slot="dest">${cityField('dest')}</div>
     <label><span>Начало поездки</span><input required type="date" name="start" min="${date()}"></label>
     <label><span>Дней</span><input required type="number" name="days" min="1" max="60"></label>
     <label><span>Человек</span><input required type="number" name="people" min="1" max="12"></label>
     <button class="gp-blue" type="submit">Начать планирование →</button>
    </form>
    <p class="gp-start-terms">Гостевой план доступен 24 часа. Начиная планирование, вы принимаете ${link('terms','условия сервиса')}. ${link('privacy','Как используются данные поездки')}</p>
    <p class="gp-info" role="status"></p>
    <div class="gp-benefits ym-show-content" id="features">
     <article>${pageIcon('rail')}<h3>От билета до заселения</h3><p>Сравните поезда и рейсы, посмотрите отели на карте. Утреннее прибытие и вечернее отправление станут границами вашего дня.</p></article>
     <article>${pageIcon('route')}<h3>Время на сам город</h3><p>Отметьте важные места. Remanso выстроит их по пути, учтёт перерывы и подскажет, в каком кафе пообедать рядом.</p></article>
     <article>${pageIcon('chat')}<h3>Помощник рядом</h3><p>Спросите, куда пойти после музея, или попросите перенести ужин. Вопрос оставит план на месте, а просьба изменить его обновит расписание.</p></article>
    </div>
    <div class="gp-example ym-show-content"><h2>Попробуйте изменить маршрут</h2><p>Выберите другой день, переставьте остановки или добавьте место из «Идей». Откройте план, чтобы подобрать транспорт и отель.</p></div>
    <section class="gp-plan" aria-label="Интерактивный пример маршрута"></section>
    <div class="gp-privacy ym-show-content">
     <h2>Ваши планы остаются личными</h2><p>Пример маршрута редактируется в этой вкладке. В полном планировщике черновик доступен 24 часа по приватному ключу. Для поиска билетов, отелей и работы ИИ нужны отдельные данные поездки. ${link('privacy','Как мы защищаем данные')}</p>
    </div></main>
   ${window.RemansoFooter()}
   </div>`;
 }
 async function get(path,params){
  const r=await fetch(apiBase+'/catalog/'+path+'?'+new URLSearchParams(params),{credentials:'omit',referrerPolicy:'no-referrer',signal:AbortSignal.timeout(22000)});
  if(!r.ok)throw Error('catalog');
  return r.json();
 }
 const popular=['Санкт-Петербург','Казань','Москва','Калуга','Екатеринбург','Сочи'];
 const cities={origin:'Москва',dest:draft?.city||'Санкт-Петербург',country:draft?.country||'',region:draft?.region||''};
 try{
   const last=JSON.parse(sessionStorage.getItem('rm_cities'));
   if(last?.dest)Object.assign(cities,last);
 }catch{}
 function cityField(key){
  const caption=key==='origin'?'Откуда':'Куда';
  return tfAC(key,caption,caption,cities[key],false,'','gp_');
 }
 function tripParams(){
  const f=find('.gp-form').elements;
  return {origin:cities.origin,start:f.start.value,days:Number(f.days.value),adults:Number(f.people.value)};
 }
 const cityContext={
  kind:'landing',form:cities,
  chooseDirection(){
   if(find('.gp-form').reportValidity())open({...tripParams(),part:'city',ideas:true,startOpen:true});
  },
  cityChanged(key){
   const {origin,dest,country,region}=cities;
   find('[data-city-slot="'+key+'"]').innerHTML=cityField(key);
   try{sessionStorage.setItem('rm_cities',JSON.stringify({origin,dest,country,region}))}catch{}
   info('');
   if(key==='dest')refreshPreview();
  }
 };
 function refreshPreview(){
  const {start,adults,days}=tripParams();
  const area=find('.gp-plan');
  const keep=draft?.city===cities.dest;
  if(!keep){
   window.RemansoMaps.beforeRender(area);
   area.replaceChildren();
   window.RemansoMaps.mount(area);
  }
  build({city:cities.dest,country:cities.country,region:cities.region,start:start||date(7),
    people:Math.max(1,Math.min(12,adults)),count:Math.max(1,Math.min(60,Math.trunc(days)))});
 }
 function assign(rows,count){
  const pool=rows.slice(0,Math.min(count*6,240)),days=Array.from({length:count},()=>[]);
  // Distribute top-ranked stops across available days and group each day's stops by distance.
  const size=Math.min(4,Math.ceil(pool.length/count));
  for(const [i,keys] of days.entries()){
    let anchor;
    for(let n=0;n<size&&pool.length && (n===0||pool.length>count-i-1);n++){
      let best=0;
      if(anchor){
       const cost=j=>exKm(anchor,pool[j])+j*.06;
       for(let j=1;j<pool.length;j++)if(cost(j)<cost(best))best=j;
       if(exKm(anchor,pool[best])>20)break;
      }
      anchor=pool.splice(best,1)[0];keys.push(anchor.id);
    }
  }
  return days;
 }
 function fill(){
  const f=find('form').elements;
  f.start.value=draft.start;f.days.value=draft.days.length;f.people.value=draft.people;
 }
 async function build(params,resume=false){
  const token=++seq;
  loading=true;info('Подбираем места в городе…');
  try{
   let {city,start,people,count,country='',region=''}=params;
   const canonical=popular.find(n=>n.toLowerCase()===city.toLowerCase());
   city=canonical||city;
   if(!resume&&!canonical){
    const options=await get('search',{q:city,resolve:true});
    city=options.find(x=>x.kind!=='country'&&x.name.toLowerCase()===city.toLowerCase())?.name||city;
   }
   const rows=await get('places',{city,external:true,...(country?{country}:{})});
   if(token!==seq||!root.isConnected)return;
   const seen=new Set();
   const valid=rows.filter(p=>p.title&&p.id&&window.RemansoMaps.validLL([p.lat,p.lon])&&!seen.has(String(p.id))&&seen.add(String(p.id))).map(p=>({...p,id:String(p.id)}));
   if(!valid.length){info('Для этого города пока нет мест с координатами. Уточните название или выберите другой город.');return}
   places=valid;
   if(city==='Санкт-Петербург')cover(valid);
   const keep=city===draft?.city && (resume||count===draft.days.length);
   const intact=keep&&draft.days.flat().every(id=>seen.has(id));
   const days=keep?draft.days.map(day=>day.filter(id=>seen.has(id))):assign(places,count);
   draft={city,country,region,start,people,key:resume&&intact?draft.key:uuid(),edited:!!(keep&&draft.edited),days};
   day=0;ideas=false;search='';store();info(keep&&!intact?'Некоторые места больше недоступны. Проверьте оставшиеся точки перед сохранением.':'');draw();
  }catch{if(token===seq)info('Не удалось загрузить места. Проверьте соединение и повторите поиск.')}
  finally{if(token===seq)loading=false}
 }
 function draw(){
  const area=find('.gp-plan'),keys=draft.days[day],byId=new Map(places.map(p=>[p.id,p]));
  const selected=new Set(draft.days.flat());
  const rows=keys.map(k=>byId.get(k)).filter(Boolean);
  const stops=rows.map((p,i)=>({name:p.title,n:i+1,type:'sight',ll:[p.lat,p.lon]}));
  const map=mapView({plan:[{stops}],key:'x-guest',destination:draft.city},[{items:stops}],{slot:'guest',h:370,interactive:true});
  const tabDate=i=>new Date(date(i,new Date(draft.start+'T12:00:00'))+'T12:00:00').toLocaleDateString('ru',{day:'numeric',month:'short'});
  const control=(act,i,name,icon,disabled=false)=>`<button type="button" data-${act}="${i}" title="${name}" aria-label="${name}" ${disabled?'disabled':''}>${icon}</button>`;
  function row(p,i,add=false){
    const idx=places.indexOf(p),prev=rows[i-1],km=prev?exKm(prev,p):0;
    return `<article class="gp-row"><div class="gp-image">${p.photo||p.photo_s3?attractionPhoto(p):pageIcon('city')}${add?'':`<b>${i+1}</b>`}</div>
     <div class="gp-place"><h3>${esc(p.title)}</h3><small>${esc(p.category||'Место')}${!add&&i?' · '+(km<1?Math.round(km*1000)+' м':km.toFixed(1)+' км')+' от предыдущей точки':''}</small>
     ${p.source&&p.url&&/^https?:\/\//.test(p.url)?`<a href="${esc(p.url)}" target="_blank" rel="noreferrer">Источник ↗</a>`:''}</div>
     <div class="gp-actions">${add?control('add',idx,'Добавить в маршрут','+',keys.length>=10||selected.size>=180):
      control('up',i,'Переместить выше','↑',i===0)+control('down',i,'Переместить ниже','↓',i===rows.length-1)+control('drop',i,'Убрать из маршрута','×')}</div></article>`;
  }
  window.RemansoMaps.beforeRender(area);
  area.innerHTML=`<div class="gp-planhead"><h2>${esc(draft.city)}</h2>
    <div class="gp-tabs">${draft.days.map((_,i)=>`<button data-gday="${i}" aria-pressed="${i===day}">День ${i+1} <small>${tabDate(i)}</small></button>`).join('')}</div>
    <button class="gp-blue" data-save ${!selected.size?'disabled':''}>Открыть маршрут →</button></div>
   <div class="gp-work">
   <div class="gp-list"><div class="gp-tools"><button aria-pressed="${!ideas}" data-gview="route">${pageIcon('route')}Маршрут</button><button aria-pressed="${ideas}" data-gview="ideas">Идеи</button>
   ${ideas?'':`<button data-gview="ideas">+ Добавить место</button>`}</div>
   ${ideas?`<input type="search" aria-label="Поиск мест" placeholder="Название или категория" value="${esc(search)}"><div class="gp-matches"></div>`:
    rows.map((p,i)=>row(p,i)).join('')+(rows.length?'':'<p>День свободен. Выберите места в «Идеях».</p>')}
   </div><div class="gp-map">${rows.length?map:'<p>Выбранные места появятся на карте</p>'}</div></div>
   <div class="gp-note">${places.some(x=>x.source)?link('sources','Википедия · CC BY-SA и OpenStreetMap · ODbL')+' · ':''}Расстояния по прямой. Этот пример хранится во вкладке. <button data-reset>Очистить</button></div>`;
  window.RemansoMaps.mount(area);
  const active=area.querySelector('[aria-pressed=true][data-gday]');
  active.parentNode.scrollLeft=active.offsetLeft-active.parentNode.offsetLeft-60;

  if(!ideas)return;
  const input=area.querySelector('input');
  const results=()=>{
   const found=places.filter(p=>!selected.has(p.id)&&(p.title+' '+p.category).toLowerCase().includes(search.toLowerCase()));
   area.querySelector('.gp-matches').innerHTML=keys.length>=10||selected.size>=180?'<p>Достигнут лимит мест. Освободите место в маршруте.</p>':
    found.slice(0,60).map(p=>row(p,0,true)).join('')||'<p>Других мест по запросу нет.</p>';
  };
  input.oninput=()=>{search=input.value;results()};results();
 }
 function cover(rows){
  const image=rows.find(p=>p.photo_s3&&p.title.includes('Спас на Крови'))||rows.find(p=>p.photo_s3||p.photo);
  if(image)find('.gp-cover').innerHTML=attractionPhoto(image,false);
 }
 async function open(params,manual){
  if(opening)return;
  opening=true;info('Открываем планировщик…');
  const btn=find('[type=submit]');btn.disabled=true;
  try{
    await beginGuest(params,manual);
    info('');
  }catch(err){info('Не удалось открыть планировщик. '+err.message)}
  finally{opening=false;btn.disabled=false}
 }
 function mount(node){
  root=node;day=0;
  const form=find('form'),f=form.elements;
  form.onsubmit=e=>{
   e.preventDefault();
   const city=cities.dest.trim();
   if(city.length<2)return info('Введите название города.');
   const origin=cities.origin.trim();
   if(origin&&origin.toLowerCase()===city.toLowerCase())return info('Укажите разные города или оставьте поле «Откуда» пустым.');
   const picks=draft?.edited&&city===draft.city?draft.days.flat():[];
   open({...tripParams(),dest:city,country:cities.country,region:cities.region,part:'ideas',picks});
  };
  find('.gp-plan').onclick=e=>{
   const b=e.target.closest('button');if(!b||loading||b.disabled||!draft)return;
   const a=b.dataset,keys=draft.days[day];
   if('reset' in a){
    if(!confirm('Удалить черновик из этой вкладки?'))return;
    clear();const area=find('.gp-plan');window.RemansoMaps.beforeRender(area);area.replaceChildren();window.RemansoMaps.mount(area);form.reset();defaults();info('Черновик удалён.');return;
   }
   if('save' in a){
    const brief={destination:draft.city,origin:cities.origin,country:draft.country,region:draft.region,start_date:draft.start,travelers:draft.people,days:draft.days.length};
    open({}, {empty:true,brief,guest:{key:draft.key,days:draft.days}});
    return;
   }
   if('gday' in a)day=Number(a.gday);
   else if('gview' in a){ideas=a.gview==='ideas';search=''}
   else{
    if('add' in a){keys.push(places[a.add].id);ideas=false}
    else if('drop' in a)keys.splice(+a.drop,1);
    else if('up' in a||'down' in a){
     const i=Number(a.up??a.down),j=i+('up' in a?-1:1);[keys[i],keys[j]]=[keys[j],keys[i]];
    }else return;
    draft.key=uuid();draft.edited=true;store();
   }
   draw();
  };
  function defaults(){f.days.value=2;f.people.value=2;f.start.value=date(7)}
  if(draft&&draft.city===cities.dest){if(draft.start<date())draft.start=date(7);fill();build(draft,true)}
  else{defaults();refreshPreview()}
  if(cities.dest!=='Санкт-Петербург')get('places',{city:'Санкт-Петербург'}).then(cover).catch(()=>{});
  if(new URLSearchParams(location.search).has('expired'))find('#gp-start p').textContent='Срок действия черновика истёк. Можно начать новую поездку.';
 }
 return {mount,html,clear,info,cityContext};
};
