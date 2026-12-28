/* Pure ranking and itinerary compatibility helpers. Dates are provider-local. */
(function (root) {
  'use strict';
  function point(p) {
    const pair = p?.ll || [p?.lat, p?.lon];
    if (!Array.isArray(pair) || pair.length !== 2 || pair.some(n => !Number.isFinite(n)) ||
        Math.abs(pair[0]) > 85.051129 || Math.abs(pair[1]) > 180 || !pair.some(Boolean)) return null;
    return pair;
  }
  function km([a,b], [c,d]) {
    const rad = Math.PI / 180;
    const h = Math.sin((c-a)*rad/2)**2 + Math.cos(a*rad)*Math.cos(c*rad)*Math.sin((d-b)*rad/2)**2;
    return 12742 * Math.asin(Math.sqrt(Math.min(1,h)));
  }
  function stops(trip) {
    return trip.plan.flatMap((day,i) => day.stops.filter(point).map(s => ({...s,ll:point(s),day:i+1})));
  }
  const norm = x => String(x || '').toLowerCase().replaceAll('ё','е').trim();
  const themes = {
    'Архитектура':/архитект|башн|дворец|усадьб|особняк/,
    'Музеи':/музе|галере|выставоч/,
    'Природа':/(?:^|[^а-я])(?:парк|сад|лес|озеро)(?:$|[^а-я])|заповед|природ|пляж|ботанич/,
    'История':/кремл|храм|собор|мечет|монастыр|памятник|истор/,
    'Прогулки':/прогул|улиц|парк|набережн|площад|сквер|бульвар/,
    'Гастрономия':/рынок|кафе|ресторан|кухн|гастро|пекарн/,
    'С детьми':/зоопарк|аквапарк|аттракцион|детск|кукол|кукольн|океанариум/
  };
  const extraThemes = {
    'Отдых':/отдых|пляж|сквер|курорт|термальн|санатор/,
    'Приключения':/веревочн|рафтинг|скалодром|тропа|поход/,
    'Шопинг':/магазин|торгов|рынок|бутик|аутлет/,
    'Ночная жизнь':/ночной клуб|бар |дискотек|караоке/,
    'Фотография':/смотров|панорам|фотограф|видовая/,
    'Пляжи':/пляж/,
    'Необычные места':/необыч|подземел|катакомб|стрит-арт/,
    'SPA':/spa|спа-|термальн|банный|сауна/,
    'Спорт':/спорт|стадион|каток|скейт|велотрек|бассейн/
  };
  const patterns=Object.entries({...themes,...extraThemes});
  function relevance(item,interests) {
    const category = item.category || ({museum:'музей',nature:'природа парк',temple:'храм',sight:'архитектура'})[item.cat] || '';
    const text=norm(category+' '+item.title);
    const wanted=norm(interests);
    return patterns.filter(([key,pattern])=>
      (wanted.includes(norm(key)) || (key==='Музеи' && /музе|искус|культур/.test(wanted))) && pattern.test(text)).length;
  }
  function recommend(items,trip,day) {
    const visits = stops(trip);
    const nearby = visits.filter(p => p.day===day+1);
    const seen = new Set(), results = [];
    for (const item of items) {
      const ll = point(item);
      if (!ll || !norm(item.title)) continue;
      const key = norm(item.title)+'|'+ll.map(n=>n.toFixed(3)).join(',');
      if (seen.has(key)) continue;
      seen.add(key);
      const included = visits.find(s => (s.attractionId && String(s.attractionId)===String(item.id)) ||
        (norm(s.name)===norm(item.title) && km(s.ll,ll)<0.3));
      const distance = Math.min(...nearby.map(s=>km(s.ll,ll)));
      const matches = relevance(item,trip.interests)>0;
      const outside = nearby.length && distance>3 ? Math.min(7,distance-2) : 0;
      const score = (included ? -100 : 0) + (matches ? 3 : 0) + 2/(0.65+distance) - outside;
      results.push({item, score, included:included?.day, distance, matches});
    }
    return results.sort((a,b)=>b.score-a.score);
  }
  // A through fare has two legs, but only one price. Never silently convert currencies.
  function estimate(trip) {
    const fares=new Set();
    const amounts={transport:0,stay:0};
    let unknown=0, estimated=false;
    for (const [group,offer] of [['transport',trip.ticketChoice?.outbound],
        ['transport',trip.ticketChoice?.return],['stay',trip.hotelChoice]]) {
      if(!offer)continue;
      const linked=group==='transport'&&offer.roundtrip_id;
      if(linked&&fares.has(linked))continue;
      const price=Number(linked?(offer.roundtrip_price??offer.price_total):offer.price_total);
      if(!Number.isFinite(price)||price<=0||(offer.currency&&offer.currency!=='RUB')){unknown++;continue}
      if(linked)fares.add(linked);
      if(offer.price_estimate)estimated=true;
      amounts[group]+=price;
    }
    const total=Math.round((amounts.transport+amounts.stay)*100)/100;
    return {...amounts,total,unknown,...(estimated?{estimated}:{}),remaining:trip.budget>0?trip.budget-total:null};
  }
  function hotelDistance(h,trip) {
    const ll = point(h), visits = stops(trip);
    if (!ll || !visits.length) return Infinity;
    return visits.reduce((a,s)=>a+km(ll,s.ll),0)/visits.length;
  }
  function ticketFit(ticket,dir,trip) {
    const inbound = dir==='return', dateIndex = inbound?1:0;
    const day = inbound ? trip.plan.at(-1) : trip.plan[0];
    const when = inbound ? ticket.departure_at : ticket.arrival_at;
    const date = trip.bookingDates?.[dateIndex];
    if (!date || !day || !when || !/^\d{4}-\d\d-\d\d[T ]\d\d:\d\d/.test(when)) return null;
    const localDate = when.slice(0,10);
    if (+when.slice(11,13)>23 || +when.slice(14,16)>59 ||
        !Number.isFinite(Date.parse(localDate)) || new Date(localDate).toISOString().slice(0,10)!==localDate) return null;
    const minutes = (+when.slice(11,13)*60 + +when.slice(14,16)) +
      (Date.parse(localDate)-Date.parse(date))/60000;
    if (!Number.isFinite(minutes)) return null;
    const buffer = ticket.mode==='rail' ? 45 : inbound ? 150 : 90;
    const visits = day.stops.filter(s=>/^([01]\d|2[0-3]):[0-5]\d/.test(s.time));
    if (!visits.length) return null;
    const conflicts = visits.filter(s=>{
      const start = +s.time.slice(0,2)*60 + +s.time.slice(3,5);
      return inbound ? start+(Number(s.minutes)||60)>minutes-buffer : start<minutes+buffer;
    });
    return {count:conflicts.length, first:conflicts[0]?.name, buffer};
  }
  function ticketImpact(item,section,trip) {
    const legs=item.legs?.length===2 ? item.legs : [item];
    const estimates=legs.map((leg,i)=>ticketFit(leg,i?'return':section,trip));
    if(estimates.some(f=>!f))return null;
    return estimates.reduce((sum,f)=>sum+f.count,0);
  }
  const api = {recommend,hotelDistance,ticketFit,ticketImpact,point,estimate,themes,relevance};
  if (typeof module!=='undefined') module.exports = api;
  else root.RemansoPlanner = api;
})(globalThis);
