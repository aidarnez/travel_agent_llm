const test = require('node:test');
const assert = require('node:assert/strict');
const {recommend,hotelDistance,ticketImpact,ticketFit} = require('../web/remanso-planner.js');
const {estimate,relevance,point} = require('../web/remanso-planner.js');

const trip={bookingDates:['2027-01-22','2027-01-24'],interests:['Музеи'],plan:[
  {stops:[{name:'Площадь',attractionId:'one',ll:[55.8,49.12],minutes:45,time:'10:00'}]},
  {stops:[]},
  {stops:[{name:'Сад',ll:[55.81,49.12],minutes:90,time:'15:45'}]}
]};
test('Ideas exclude invalid coordinates, collapse repeats and deprioritize scheduled places',()=>{
 const rows=recommend([
   {title:'Площадь',id:'one',lat:55.8,lon:49.12},
   {title:'Собор',lat:55.85,lon:49.12},
   {title:'Галерея',cat:'museum',lat:55.803,lon:49.12},
   {title:'Галерея',cat:'museum',lat:55.803,lon:49.12},
   {title:'Нет точки',lat:0,lon:0},{title:'Ошибка',lat:91,lon:49}
 ],trip,0);
 assert.deepEqual(rows.map(x=>x.item.title),['Галерея','Собор','Площадь']);
 assert.equal(rows[2].included,1);
 assert.ok(rows[0].matches && rows[0].distance<.4);
});
test('Hotel proximity uses all days, never presents missing coordinates as zero',()=>{
 assert.ok(hotelDistance({lat:55.805,lon:49.12},trip)<0.6);
 assert.equal(hotelDistance({lat:null,lon:null},trip),Infinity);
});
test('Arrival next day and return before last visit ends cost two visits',()=>{
 const bad={legs:[{mode:'rail',arrival_at:'2027-01-23T06:00:00+03:00'},
    {mode:'rail',departure_at:'2027-01-24T17:10:00+03:00'}]};
 assert.equal(ticketImpact(bad,'roundtrip',trip),2);
 assert.equal(ticketFit({arrival_at:'2027-01-22T07:30:00+03:00'},'outbound',trip).count,0);
 assert.equal(ticketFit({departure_at:'2027-01-24T20:30:00+03:00'},'return',trip).count,0);
 assert.equal(ticketImpact({},'outbound',trip),null);
 assert.equal(ticketImpact(bad,'roundtrip',{...trip,bookingDates:[]}),null);
});
test('Linked fares count once, hotel price covers the entire stay',()=>{
 const fare={roundtrip_id:'pair',roundtrip_price:12500,price_total:12500};
 assert.deepEqual(estimate({budget:16000,ticketChoice:{outbound:fare,return:{...fare,price_total:null}},
   hotelChoice:{price_total:4000,nights:2}}),{transport:12500,stay:4000,total:16500,remaining:-500,unknown:0});
});
test('Currencies and uncertain offers are never silently counted as roubles',()=>{
 assert.deepEqual(estimate({ticketChoice:{outbound:{price_total:2150.5},return:{price_total:111,currency:'EUR'}},
   hotelChoice:{}}),{transport:2150.5,stay:0,total:2150.5,remaining:null,unknown:2});
});
test('Proximity, category, duplicate visits and day selection',()=>{
 const options=[{title:'Музей на окраине',lat:56.2,lon:49.12},
  {title:'Картинная галерея',lat:55.802,lon:49.12},{title:'ТЦ',lat:55.8,lon:49.12}];
 const first=recommend(options,trip,0);
 assert.equal(first[0].item.title,'Картинная галерея');
 assert.equal(first.at(-1).item.title,'Музей на окраине');
 assert.equal(recommend(options,trip,1)[0].distance,Infinity);
 assert.equal(point({ll:'12'}),null);
 assert.equal(point({lat:86,lon:90}),null);
 assert.ok(Number.isFinite(hotelDistance(options[1],{plan:[{stops:[options[2]]}]})));
});
test('A homonym or part of another word does not turn an estate into a garden',()=>{
 assert.equal(relevance({title:'Усадьба'},['Природа']),0);
 assert.equal(relevance({title:'Автопарк'},['Природа']),0);
 assert.equal(relevance({title:'Музей архитектуры'},['Музеи','Архитектура']),2);
});
test('Night trains and invalid local timestamps',()=>{
 const leg=date=>ticketFit({mode:'rail',departure_at:date},'return',trip);
 assert.equal(leg('2027-01-25T00:35:00+03:00').count,0);
 assert.equal(leg('2027-01-24T17:59:00+03:00').count,1);
 assert.equal(leg('2027-01-24T18:00:00+03:00').count,0);
 assert.equal(leg('2027-02-31T17:59'),null);
 assert.equal(leg('2027-01-24T24:61'),null);
});
test('Rail estimates keep the estimated flag through the total and budget',()=>{
 const cost=estimate({ticketChoice:{outbound:{price_total:3959.72,price_estimate:true},
   return:{price_total:5075.94,price_estimate:true}},hotelChoice:{price_total:8670}});
 assert.equal(cost.estimated,true);
 assert.equal(cost.total,17705.66);
});
