window.RemansoBooking = function ({
  esc,rub,state,api,on,render,curChat,wsReplace,toast,bookingRecord,bookingSelectionKey,bookingSelections,previewTrip,savePreviewFilters,
  bookingDateLabel,bookingLocationLabel,bookingTimeLabel,bookingMoney,bookingMeal,bookingHotelMedia,
  actualHotel,actualTicket,bookingTicketTile,bookingHotelTile,bookingStatus,bookingPreviewNotice,bookingHotelsMap
}) {
  const ui={trip:null,tab:'tickets',panel:'',draft:null,leg:'outbound',hotelSort:'rating',saving:false};
  const direction=[['outbound','Туда'],['return','Обратно'],['roundtrip','Туда-обратно']];
  const mode=[['both','Поезд и самолёт'],['rail','Поезд'],['avia','Самолёт']];
  const periods=[['any','Любое'],['morning','Утро'],['day','День'],['evening','Вечер'],['night','Ночь'],['exact','Точное время']];
  const titles={mode:'Вид транспорта',budget:'Бюджет',time:'Время отправления и прибытия',location:'Расположение',rating:'Оценка гостей',more:'Ещё фильтры'};
  const clock=m=>String(Math.floor(m/60)).padStart(2,'0')+':'+String(m%60).padStart(2,'0');
  const filters=(t,rec,scope=ui.tab)=>({
    ...(scope==='hotel'?{budget_unit:'stay',breakfast:'any',radius_km:2}:{
      itinerary:t.bookingDates?.[1]&&t.bookingDates[1]!==t.bookingDates[0]?'roundtrip':'outbound',mode:'both',sort:'price'
    }),...t.bookingFilters?.[scope],...rec?.filters?.[scope]
  });
  let buttonScope='tickets';
  const button=(label,action,value='',pressed=null,cls='chip')=>`<button type="button" class="${cls}" data-bf-act="${action}" data-bf-val="${esc(String(value))}" ${action==='open'?`aria-expanded="${ui.panel===value&&ui.tab===buttonScope}"`:''} ${pressed===null?'':`aria-pressed="${pressed}"`} ${ui.saving?'disabled':''}>${esc(label)}</button>`;
  const pills=(options,value,action)=>`<div class="bo-pills">${options.map(([v,label])=>button(label,action,v,value===v)).join('')}</div>`;
  const field=(name,label,value,options=null,numeric=false)=>{
    const attrs=`data-bf-field="${name}" aria-label="${esc(label)}" ${numeric?'data-bf-number':''}`;
    return `<label class="field">${label}${options?`<select ${attrs}>${options.map(([v,l])=>`<option value="${esc(String(v))}" ${String(v)===String(value??'')?'selected':''}>${esc(l)}</option>`).join('')}</select>`:
      `<input ${attrs} ${numeric?'type="number" min="0" step="1"':'maxlength="120"'} value="${esc(String(value??''))}">`}</label>`;
  };
  const check=(n,label,v)=>`<label class="tf-chk"><input type="checkbox" data-bf-field="${n}" ${v?'checked':''}> ${label}</label>`;
  function toolbar(f,scope,sort,options) {
    const hotel=scope==='hotel';
    const time=['outbound','return'].some(d=>(f.mode!=='avia'&&f[d]?.include_overnight!=null&&f[d].include_overnight!==(f.flexible_dates??true))||['departure','arrival'].some(k=>f[d]?.[k]?.period&&f[d][k].period!=='any'));
    const more=hotel?['hotel_type','private_room','private_bath','kitchen','parking','pets']:['max_duration','station','bags','refundable','seat_category'];
    const count=more.filter(k=>f[k]).length;
    const picker=`<label class="bo-sort" title="Сортировка"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><path d="M7 20V4l-4 4m4-4 4 4m6-4v16l-4-4m4 4 4-4"/></svg><span>${esc(options.find(([v])=>v===sort)?.[1])}</span>
      <select data-bf-field="sort" aria-label="Сортировка" ${ui.saving?'disabled':''}>${options.map(([v,l])=>`<option value="${v}" ${v===sort?'selected':''}>${l}</option>`).join('')}</select></label>`;
    return `<div class="bo-strip" role="group" aria-label="Фильтры и сортировка">
      <div class="bo-rail" data-filter-rail="${scope}">
       ${hotel?'':button(f.mode==='both'?'Транспорт':mode.find(([v])=>v===f.mode)?.[1],'open','mode',f.mode!=='both')}
       ${button(f.budget?'До '+rub(f.budget)+(hotel&&f.budget_unit==='night'?' за ночь':''):'Цена','open','budget',!!f.budget)}
       ${hotel?button(f.landmark||f.district||'Район','open','location',!!(f.landmark||f.district))+
        button(f.min_rating?'Оценка '+f.min_rating+'+':'Оценка','open','rating',!!f.min_rating)+
        button('Завтрак','quick','breakfast',f.breakfast==='included')+button('Бесплатная отмена','quick','free_cancellation',!!f.free_cancellation):
        button(time?'Время задано':'Время','open','time',time)+button('Без пересадок','quick','max_transfers',f.max_transfers===0)}
       ${button(count?'Ещё · '+count:'Ещё','open','more',!!count,'chip bo-more-btn')}
      </div>${picker}</div>`;
  }
  function timeEditor(f,t) {
    const leg=ui.leg,back=leg==='return',date=t.bookingDates?.[+back];
    const adjacent=date?new Date(Date.parse(date)+(back?1:-1)*86400000):null;
    const label=adjacent&&Number.isFinite(adjacent.getTime())?bookingDateLabel(adjacent.toISOString()):'';
    const extra=back?'Также поезда после полуночи'+(label?' · '+label:' следующего дня')+' до 06:00':
      'Также поезда накануне'+(label?' · '+label:'')+' с 18:00, с прибытием '+(date?bookingDateLabel(date):'в первый день');
    const enabled=f[leg]?.include_overnight??f.flexible_dates??true;
    return pills(direction.slice(0,2),leg,'leg')+
      (f.mode==='avia'?'':check(leg+'.include_overnight',extra,enabled))+
      [['departure','Отправление'],['arrival','Прибытие']].map(([kind,label])=>{
        const rule=f[leg]?.[kind]||{}, prefix=leg+'.'+kind;
        return '<div class="bo-time">'+field(prefix+'.period',label,rule.period||'any',periods)+(rule.period==='exact'?
          ['from','to'].map((bound,index)=>{
            const periodKey=bound+'_minutes',value=rule[periodKey]??(index?(kind==='arrival'?rule.minutes??1080:1439):(kind==='departure'?rule.minutes??480:0));
            return `<label class="field bo-clock"><span>${index?'До':'С'} <output>${clock(value)}</output></span><input class="range" type="range" min="0" max="1439" value="${value}" aria-label="${label} ${index?'до':'с'}" aria-valuetext="${clock(value)}" data-bf-field="${prefix}.${periodKey}" data-bf-number></label>`;
          }).join(''):'')+'</div>';
      }).join('');
  }
  function editor(t) {
    const f=ui.draft,hotel=ui.tab==='hotel';
    let html='';
    if(ui.panel==='mode')html=pills(mode,f.mode,'mode');
    if(ui.panel==='budget')html=(hotel?field('budget_unit','Как считать бюджет',f.budget_unit,[['stay','За весь срок'],['night','За ночь']]):'')+
      field('budget',hotel?'Лимит, ₽':'За одно направление для всех пассажиров, ₽',f.budget,null,true)+
      (!hotel&&t.budget?'<p class="sub">Бюджет всей поездки · '+esc(rub(t.budget))+'</p>':'');
    if(ui.panel==='time')html=timeEditor(f,t);
    if(ui.panel==='rating')html=field('min_rating','Минимальная оценка',f.min_rating,[['','Любая'],[8,'8+'],[9,'9+']],true);
    if(ui.panel==='location'){
      const places=[...new Set([...(f.landmark?[f.landmark]:[]),...(t.plan||[]).flatMap(day=>(day.stops||[]).filter(stop=>Array.isArray(stop.ll)).map(stop=>stop.name))])];
      html=field('district','Район или адрес',f.district)+(places.length?
        field('landmark','Рядом с местом из маршрута',f.landmark,[['','Любое место'],...places.map(n=>[n,n])]):field('landmark','Рядом с местом',f.landmark))+
        field('radius_km','Расстояние по прямой',f.radius_km,[[.5,'До 500 м'],[1,'До 1 км'],[2,'До 2 км'],[5,'До 5 км']],true);
    }
    if(ui.panel==='more')html=hotel?
      field('hotel_type','Тип жилья',f.hotel_type,[['','Любой'],['hotel','Отель'],['apartments','Апартаменты'],['hostel','Хостел'],['guest_house','Гостевой дом']])+
      [['private_room','Отдельный номер'],['private_bath','Свой санузел'],['kitchen','Кухня'],['parking','Парковка'],['pets','Можно с питомцем']].map(([n,l])=>check(n,l,f[n])).join(''):
      field('max_duration','Максимум в пути',f.max_duration,[['','Любое время'],[180,'До 3 ч'],[360,'До 6 ч'],[720,'До 12 ч'],[960,'До 16 ч']],true)+
      field('station','Аэропорт или вокзал',f.station)+(f.mode==='rail'?'':check('bags','С багажом',f.bags)+check('refundable','Возвратный тариф',f.refundable))+
      (f.mode==='avia'?'':field('seat_category','Тип вагона',f.seat_category,[['','Любой'],['SEDENTARY','Сидячий'],['COMPARTMENT','Купе'],['RESERVED_SEAT','Плацкарт'],['LUX','СВ']]));
    return `<aside id="booking-filter-editor" class="bo-editor" aria-label="${titles[ui.panel]}"><div class="row"><h3 class="h">${titles[ui.panel]}</h3>
      <button type="button" class="btn sm ghost" data-bf-act="close" aria-label="Закрыть фильтры" ${ui.saving?'disabled':''}>×</button></div>
      <fieldset ${ui.saving?'disabled':''}>${html}</fieldset>${ui.error?`<p class="err" role="alert">${esc(ui.error)}</p>`:''}
      <div class="bo-pills">${button('Сбросить','clear','',null,'btn ghost')}${button(ui.saving?'Применяем…':'Показать','apply','',null,'btn')}</div></aside>`;
  }
  function boDetails(id,summary,body) {
    return `<details data-bo-more="${id}" ${state.bookingMore?.[id]?'open':''}><summary>${summary}</summary>${body}</details>`;
  }
  function boPick(item, section, key, t, preliminary) {
    if (preliminary || !key) return '<span class="sub">Предварительная цена</span>';
    const disabled = bookingSelections.has(bookingSelectionKey(t, section));
    return '<button type="button" class="btn sm" data-bo-choose="' + section + '" data-bo-id="' + esc(String(item.id)) +
      '" data-bo-key="' + esc(key) + '"' + (disabled ? ' disabled' : '') + '>' +
      'Выбрать' + '</button>';
  }

  function boTicketCard(item, section, row, t) {
    const legs = item.legs?.length === 2 ? item.legs : [item];
    if(legs.length===1){
      const terms=[item.reason,item.details,item.unverified?.length?'Не подтверждено: '+item.unverified.join(', '):''].filter(Boolean);
      return bookingTicketTile(item,section)+(terms.length?'<p class="sub">'+esc(terms.join(' · '))+'</p>':'');
    }
    const cards = legs.map((leg,i) => '<div class="booking-direction"><div class="label">' +
      (section === 'return' || i ? 'Обратно' : 'Туда') + '</div>' +
      bookingTicketTile(item.separate_tickets?leg:{...leg,price_total:null},i?'return':section,{summary:true}) + '</div>').join('');
    return '<div class="booking-section"><div class="booking-recommended">' + cards + '</div>' +
      '<div class="booking-card-actions"><strong>' + esc(bookingMoney(item)) + '</strong> ' +
      esc([item.separate_tickets?'Два отдельных билета':'',item.reason].filter(Boolean).join(' · ')) +
      (item.unverified?.length?' · Не подтверждено: '+esc(item.unverified.join(', ')):'') +
      boPick(item,section,row.key,t,row.preliminary) + '</div></div>';
  }

  function boStatus(rec, key) {
    const row = rec?.sections?.[key];
    if (row?.status === 'disabled') return '<p class="sub">Поиск Туту отключён.</p>';
    if ((row?.result?.nearest || []).length && row?.status !== 'loading') return '';
    return bookingStatus(rec, key);
  }

  function boVisibleRows(row) {
    const exact = row?.result?.items || [];
    return {items: exact.length ? exact : row?.result?.nearest || [], nearest: !exact.length && !!row?.result?.nearest?.length};
  }

  function controls(t,rec,scope) {
    if(ui.trip!==t.apiId){Object.assign(ui,{trip:t.apiId,fit:false,tab:'tickets',panel:'',draft:null,error:'',saving:false,hotelSort:'rating'});state.bookingMore={};}
    buttonScope=scope;
    const f=filters(t,rec,scope),hotel=scope==='hotel';
    const options=hotel?[['rating','По оценке'],['proximity','Ближе к маршруту'],['price','Дешевле']]:[['price','Дешевле'],['duration','Быстрее'],['departure','Раньше']];
    return '<div data-filter-scope="'+scope+'">'+toolbar(f,scope,hotel?ui.hotelSort:f.sort,options)+
      (ui.panel&&ui.tab===scope?editor(t):'')+'</div>';
  }

  function columns(t,rec,draftCard){
    const column=dir=>{
      const back=dir==='return',row=rec?.sections?.[dir],saved=actualTicket(t,dir)?.item;
      const {items,nearest}=boVisibleRows(row);
      const date=row?.search_dates?.[back?'end_date':'start_date']||t.bookingDates?.[+back];
      const title=back?'Обратно':'Туда';
      const route=[t.brief?.origin||t.from,t.destination];if(back)route.reverse();
      // Respect the selected supplier ordering. Prioritize feasibility only on request.
      const rank=x=>window.RemansoPlanner?.ticketFit(x,dir,t)?.count??Infinity;
      const ordered=canRank&&ui.fit===true&&!row?.preliminary?
        items.slice().sort((a,b)=>rank(a)-rank(b)):items;
      const best=saved||ordered[0],others=ordered.filter(x=>String(x.id)!==String(best?.id));
      const show=(x,chosen)=>draftCard?draftCard(x,dir,chosen):chosen?bookingTicketTile(x,dir,{saved:true}):boTicketCard(x,dir,row,t);
      const status=boStatus(rec,dir);
      const normal=others.filter(x=>!x.overnight),night=others.filter(x=>x.overnight);
      const more=(key,rows,label)=>rows.length?boDetails(key,label+' · '+rows.length,rows.map(item=>show(item,false)).join('')):'';
      const overnightDate=bookingDateLabel(night[0]?.departure_at);
      const choices=more(dir+'-overnight',night,(back?'Ночью ':'Вечером ')+overnightDate)+
        more(dir,normal,best?.overnight?'Выезд '+bookingDateLabel(date):'Ещё варианты');
      const headingDate=best?.overnight?bookingDateLabel(best.departure_at):bookingDateLabel(date);
      return `<section class="bo-column" aria-label="${title}"><header><div><h3>${title}</h3><span>${esc(headingDate)}</span></div><p>${esc(route.filter(Boolean).join(' → '))}</p></header>
       <div class="bo-best">${nearest?'<p class="bo-uncertain">Ближайшие варианты. Проверьте условия.</p>':''}
       ${best?show(best,!!saved):''}${status}</div>
       ${choices?`<div class="bo-other">${choices}</div>`:''}</section>`;
    };
    const canRank=!draftCard&&['outbound','return'].some(dir=>{
      const row=rec?.sections?.[dir];
      if(!row||row.preliminary||!window.RemansoPlanner)return false;
      const losses=boVisibleRows(row).items.map(x=>window.RemansoPlanner.ticketFit(x,dir,t)?.count).filter(Number.isFinite);
      return new Set(losses).size>1;
    });
    const toggle=canRank?'<button type="button" class="chip" data-bf-act="fit" aria-pressed="'+(ui.fit===true)+'">Сначала совместимые с маршрутом</button>':'';
    return toggle+'<div class="bo-columns booking-recommended">'+column('outbound')+column('return')+'</div>';
  }
  function road(t,rec) {
    if(!rec?.sections?.roundtrip)return columns(t,rec);
    const section=filters(t,rec,'tickets').itinerary,row=rec?.sections?.[section];
    const {items,nearest}=boVisibleRows(row);
    const saved=['outbound','return'].map(d=>{const x=actualTicket(t,d)?.item;return x?'<div class="booking-direction"><div class="label">'+(d==='outbound'?'Туда':'Обратно')+'</div>'+bookingTicketTile(x,d,{saved:true})+'</div>':''}).join('');
    const card=x=>boTicketCard(x,section,row,t);
    const ranked=!row?.preliminary&&items.length>1&&window.RemansoPlanner
      ? items.map(item=>({item,loss:window.RemansoPlanner.ticketImpact(item,section,t)})).filter(r=>r.loss!==null).sort((a,b)=>a.loss-b.loss):[];
    const canImprove=ranked.length&&ranked[0].loss<window.RemansoPlanner.ticketImpact(items[0],section,t);
    const prefer=canImprove&&ui.fit!==false;
    const featured=prefer?ranked[0].item:items[0];
    const savedForSearch=section==='roundtrip'?!!(t.ticketChoice?.outbound&&t.ticketChoice?.return):!!t.ticketChoice?.[section];
    const ordered=prefer?[featured,...items.filter(x=>x!==featured)]:items;
    const alternatives=ordered.slice(savedForSearch?0:1);
    const toggle=canImprove?'<button type="button" class="chip" data-bf-act="fit" aria-pressed="'+prefer+'">Учитывать план дня</button>':'';
    return (saved?'<div class="booking-recommended">'+saved+'</div>':'')+boStatus(rec,section)+
      (nearest?'<p class="bo-uncertain">Ближайшие варианты</p>':'')+
      toggle+(prefer?'<p class="sub">Сначала вариант с меньшим числом пересечений. Остальные — по выбранной сортировке.</p>':'')+
      (!savedForSearch&&featured?card(featured):'')+
      (alternatives.length?boDetails('tickets','Посмотреть другие варианты · '+alternatives.length,alternatives.map(card).join('')):'');
  }
  function close() {
    const previous=ui.panel;
    Object.assign(ui,{panel:'',draft:null,error:''});render();
    document.querySelector('[data-filter-scope="'+ui.tab+'"] [data-bf-act="open"][data-bf-val="'+previous+'"]')?.focus({preventScroll:true});
  }
  async function save(values,editorOpen=false) {
    if(state.tab==='new'){
      if(savePreviewFilters(ui.tab,values)){ui.panel='';ui.draft=null;render()}
      return;
    }
    const chat=curChat(),t=state.trip,tab=ui.tab;
    if(!chat||!t?.apiId||ui.saving)return;
    Object.assign(ui,{saving:true,error:''});render();
    try{
      const a=await api('/trips/'+t.apiId+'/booking-filters',{method:'PATCH',body:{[tab]:values},timeout:12000});
      if(ui.trip===t.apiId){ui.saving=false;if(editorOpen){ui.panel='';ui.draft=null;}}
      wsReplace(a,chat);
    }catch(error){
      if(ui.trip!==t.apiId)return;
      ui.saving=false;
      if(editorOpen)ui.error=error.message;else toast(error.message);
      if(curChat()===chat)render();
    }
  }
  async function choose(b) {
    const chat=curChat(),t=state.trip,section=b.dataset.boChoose;
    if(!chat||!t?.apiId)return;
    const lock=bookingSelectionKey(t,section);
    if(bookingSelections.has(lock))return;
    bookingSelections.add(lock);b.disabled=true;
    try{
      const a=await api('/trips/'+t.apiId+'/choice',{method:'PATCH',body:{kind:section,item_id:b.dataset.boId,search_key:b.dataset.boKey,enhanced:true}});
      wsReplace(a,chat);if(curChat()===chat)toast(section==='hotel'?'Отель добавлен в поездку':'Билеты добавлены в поездку');
    }catch(error){if(curChat()===chat)toast(error.message);}
    finally{bookingSelections.delete(lock);if(curChat()===chat)render();}
  }
  function write(control) {
    const path=control.dataset.bfField,parts=path.split('.');
    const target=parts.slice(0,-1).reduce((obj,key)=>obj[key]??={},ui.draft);
    target[parts.at(-1)]=control.type==='checkbox'?control.checked:control.hasAttribute('data-bf-number')?
      (control.value===''||path==='budget'&&Number(control.value)===0?null:Number(control.value)):control.value.trim();
  }
  on('toggle',event=>{
    const id=event.target.dataset?.boMore;
    if(id)state.bookingMore={...state.bookingMore,[id]:event.target.open};
  },true);
  on('click',event=>{
    const b=event.target.closest('[data-bf-act],[data-bo-choose]');
    if(!b||b.disabled||!b.closest('.bo-view'))return;
    event.stopImmediatePropagation();
    if(b.dataset.boChoose){void choose(b);return;}
    const scope=b.closest('[data-filter-scope]')?.dataset.filterScope;
    if(scope&&ui.tab!==scope)Object.assign(ui,{tab:scope,panel:'',draft:null});
    if(b.dataset.bfAct==='fit'){ui.fit=ui.fit===false;render();return;}
    const t=state.tab==='new'?previewTrip():state.trip;
    if(!t)return;
    const {bfAct:action,bfVal:value}=b.dataset, f=filters(t,state.tab==='new'?null:bookingRecord(t));
    if(action==='quick'){
      ui.panel='';ui.draft=null;
      void save({[value]:value==='breakfast'?(f.breakfast==='included'?'any':'included'):value==='max_transfers'?(f.max_transfers===0?null:0):!f[value]});
    }
    else if(action==='open'){if(ui.panel===value){close();return;}Object.assign(ui,{panel:value,draft:structuredClone(f),leg:'outbound',error:''});render();const panel=document.querySelector('.bo-editor');panel?.querySelector('button')?.focus({preventScroll:true});panel?.scrollIntoView({block:'nearest'});}
    else if(action==='close')close();
    else if(action==='leg'){ui.leg=value;render();}
    else if(action==='mode'){ui.draft.mode=value;render();}
    else if(action==='clear'){
      const time=()=>Object.fromEntries(['departure','arrival'].map(n=>[n,{period:'any',from_minutes:null,to_minutes:null}]));
      const resets={mode:{mode:'both'},budget:{budget:null,budget_unit:'stay'},location:{district:'',landmark:'',radius_km:2},rating:{min_rating:null},
        time:{outbound:{...time(),include_overnight:null},return:{...time(),include_overnight:null}},more:ui.tab==='hotel'?{hotel_type:'',private_room:false,private_bath:false,kitchen:false,parking:false,pets:false}:
          {max_duration:null,station:'',bags:false,refundable:false,seat_category:''}};
      Object.assign(ui.draft,resets[ui.panel]);render();
    }else if(action==='apply'){
      for(const control of document.querySelectorAll('.bo-editor [data-bf-field]'))write(control);
      void save(ui.draft,true);
    }
  },true);
  on('input',event=>{
    const control=event.target;
    if(!ui.draft||!control.closest('.bo-editor')||!control.dataset.bfField)return;
    write(control);
    if(control.type==='range'){
      const time=clock(Number(control.value));
      control.closest('label').querySelector('output').textContent=time;
      control.setAttribute('aria-valuetext',time);
    }
  },true);
  on('change',event=>{
    const control=event.target,path=control.dataset?.bfField;
    if(!path||!control.closest('.bo-view'))return;
    if(path==='sort')Object.assign(ui,{tab:control.closest('[data-filter-scope]').dataset.filterScope,panel:'',draft:null});
    if(path==='sort'&&ui.tab==='hotel'){ui.hotelSort=control.value;render();}
    else if(path==='sort')void save({sort:control.value});
    else if(ui.draft&&control.closest('.bo-editor')){
      write(control);
      if(path.endsWith('.period')){render();document.querySelector('[data-bf-field="'+path+'"]')?.focus({preventScroll:true});}
    }
  },true);
  on('keydown',event=>{if(event.key==='Escape'&&ui.panel&&!ui.saving&&['new','trip','book','hotels'].includes(state.tab)){event.preventDefault();close();}},true);
  return {controls,columns,road,hotelSort:()=>ui.hotelSort};
};
