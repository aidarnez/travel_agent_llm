/* Run with: node --test tests/test_web_map.js */
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const web = path.join(__dirname, '..', 'web');

test('Dining cards keep a food drawing underneath verified venue photos and load no stock images', () => {
  const html = fs.readFileSync(path.join(web, 'index.html'), 'utf8');
  const source = html.slice(html.indexOf('function diningPhoto('), html.indexOf('function routeStopPhoto('));
  const scope = {art: scene => '<svg>'+scene+'</svg>', esc: String};
  vm.runInNewContext(source, scope);
  const cafe = {name:'Кафе', meal:'breakfast'};
  for (const url of [undefined, '', '/dining/coffee.webp', 'javascript:bad()']) {
    assert.equal(scope.diningPhoto(cafe,url), '<span class="dining-photo"><svg>food</svg></span>');
  }
  const real = scope.diningPhoto(cafe,'https://example.org/cafe.jpg');
  assert.match(real, /<svg>food<\/svg><img [^>]*src="https:\/\/example.org\/cafe.jpg"/);
  assert.doesNotMatch(html, /Фото для примера|Тематическая фотография|data-dining-fallback/);
});

test('Catalog photo events are captured and show credit for the fallback that loaded', () => {
  const html = fs.readFileSync(path.join(web, 'index.html'), 'utf8');
  const photoCode = html.slice(html.indexOf('function standardWikiImage('), html.indexOf('async function exPlaces('));
  const eventCode = html.slice(html.indexOf("on('load',e=>"), html.indexOf("},true);", html.indexOf("on('error',e=>")) + 8);
  const listeners = {};
  const scope = {URL, esc: String, on: (event, fn, capture) => {
    assert.equal(capture, true);
    listeners[event] = fn;
  }};
  vm.createContext(scope);
  vm.runInContext(photoCode + eventCode, scope);
  const previous = 'https://storage.example/photos/previous.jpg';
  const current = 'https://storage.example/photos/current.jpg';
  const markup = scope.attractionPhoto({photo_s3: current, photo: previous});
  assert.doesNotMatch(markup, /onload=|onerror=/);
  const credit = {hidden: true};
  const img = {
    tagName: 'IMG', src: current, dataset: {attractionFallback: previous},
    hasAttribute: name => name === 'data-attraction-fallback',
    closest: () => ({querySelector: () => credit}), classList: new Set()
  };
  listeners.error({target: img});
  assert.equal(img.src, previous);
  listeners.load({target: img});
  assert(img.classList.has('ok'));
  assert.equal(credit.hidden, false);
  const reopened = scope.attractionPhoto({photo_s3: current, photo: previous}, false);
  assert(reopened.includes(`src="${previous}"`));
  assert.match(reopened, /data-attraction-used-fallback="1"/);
});

test('API trips keep missing/invalid coordinates null instead of synthesizing locations', () => {
  const html = fs.readFileSync(path.join(web, 'index.html'), 'utf8');
  const valid = html.slice(html.indexOf('function validMapLL('), html.indexOf('function mapView('));
  const day = html.slice(html.indexOf('function dayItems('), html.indexOf('function tipsFor('));
  const scope = {CITIES:{x1:{flights:[], hotels:[]}}, hm:s=>+s.split(':')[0],
    geo:()=>{throw Error('API trip must not use demo coordinates');}};
  vm.createContext(scope);
  vm.runInContext(valid+day, scope);
  const items = scope.dayItems({api:true, key:'x1', plan:[{stops:[
    {ll:[59.94,30.31],name:'Real',time:'10:00'},
    {ll:null,name:'Unknown',time:'11:00'},
    {ll:[180,1],name:'Invalid',time:'12:00'},
    {ll:[0,0],name:'Placeholder',time:'13:00'}
  ]}]}, 0);
  assert.deepEqual(JSON.parse(JSON.stringify(items.map(x=>x.ll))), [[59.94,30.31],null,null,null]);
});

function fixture() {
  class Element {
    constructor(tag='div') {this.tag=tag;this.tagName=tag.toUpperCase();this.children=[];this.dataset={};this.style={};this.hidden=false;this.isConnected=true;this.clientHeight=320;this.events={};}
    get offsetWidth(){return 70;}
    get classList(){return {toggle:(token,on)=>{
      const classes=new Set(this.className.split(' '));
      if(on)classes.add(token);else classes.delete(token);
      this.className=[...classes].join(' ');
    }};}
    append(...els){for (const el of els){if(el.parent)el.remove();el.parent=this;el.isConnected=this.isConnected;this.children.push(el);if(el.tag==='link'||el.tag==='script')queueMicrotask(()=>el.onload?.());}}
    replaceChildren(...els){this.children=[];this.append(...els);}
    remove(){if(this.parent)this.parent.children=this.parent.children.filter(x=>x!==this);this.isConnected=false;}
    replaceWith(el){const p=this.parent;if(el.parent&&el.parent!==p)el.remove();const i=p.children.indexOf(this);p.children[i]=el;el.parent=p;el.isConnected=true;this.isConnected=false;}
    querySelector(sel){return this.children.find(x=>'.'+x.className===sel);}
    querySelectorAll(sel){assert.equal(sel,'[data-remanso-map]');return this.children.filter(x=>x.dataset.remansoMap);}
    addEventListener(name,fn){(this.events[name] ||= []).push(fn);}
    removeEventListener(name,fn){this.events[name]=(this.events[name]||[]).filter(x=>x!==fn);}
    emit(name,event={}){for(const fn of this.events[name]||[])fn({preventDefault(){},stopPropagation(){},stopImmediatePropagation(){},...event});}
    setAttribute(name,value){this[name]=value;}
    showModal(){this.open=true;}
    getBoundingClientRect(){return {left:40,top:40,right:600,bottom:500};}
    close(){this.open=false;this.emit('close');}
    focus(){this.focused=true;}
    getAttribute(name){return this[name] || null;}
  }
  const instances=[], callbacks = {};
  class FakeMap {
    constructor(options){this.options=options;this.events={};this.sources={};instances.push(this);
      for(const key of ['scrollZoom','dragPan','boxZoom','keyboard','doubleClickZoom','touchZoomRotate'])
        this[key]={enabled:!!options.interactive,enable(){this.enabled=true;},disable(){this.enabled=false;}};
    }
    addControl(control,position){(this.controls ||= []).push({control,position,element:control.onAdd?.(this)});}
    on(event, fn){(this.events[event] ||= []).push({fn});}
    once(event, fn){(this.events[event] ||= []).push({fn,once:true});}
    emit(event, data){const list=[...(this.events[event]||[])];this.events[event]=list.filter(e=>!e.once);list.forEach(e=>e.fn(data));}
    isStyleLoaded(){return true;}
    addSource(id, source){this.sources[id]={data:source.data,setData(data){this.data=data;}};}
    getSource(id){return this.sources[id];}
    addLayer(layer){this.layer=layer;}
    fitBounds(bounds, options){this.bounds=bounds;this.fitOptions=options;}
    project([lon,lat]){return {x:lon*1000,y:lat*1000};}
    jumpTo(options){this.camera=options;}
    resize(){this.resized=true;}
    remove(){this.removed=true;for(const {control} of this.controls||[])control.onRemove?.();}
    setStyle(style,options){
      this.style=style;this.sources={};this.styleOptions=options;
      const source={
        version:8,sources:{base:{type:'vector',url:'https://example.test/tiles',attribution:'© OpenStreetMap'}},layers:[
          {id:'place',type:'symbol','source-layer':'place',layout:{'text-field':['coalesce',['get','name_en'],['get','name']],'text-size':12}},
          {id:'road',type:'symbol','source-layer':'transportation_name',layout:{'text-field':['concat',['get','name:latin'],'\n',['get','name:nonlatin']]}},
          {id:'legacy',type:'symbol',layout:{'text-field':'{name_en} / {name}'}},
          {id:'shield',type:'symbol',layout:{'text-field':['to-string',['get','ref']]}},
          {id:'house',type:'symbol',layout:{'text-field':'{housenumber}'}},
          {id:'icon',type:'symbol',layout:{'icon-image':'park'}},
          {id:'background',type:'background',paint:{'background-color':'#fff'}},
          {id:'water',type:'fill',source:'base','source-layer':'water',paint:{'fill-color':'#ddd'}},
          {id:'park',type:'fill','source-layer':'park',paint:{'fill-color':'#aaa'}},
          {id:'landcover_wood',type:'fill','source-layer':'landcover',paint:{'fill-color':'#aaa','fill-pattern':'wood-pattern','fill-opacity':0.8}},
          {id:'building',type:'fill','source-layer':'building',paint:{'fill-color':'#aaa','fill-outline-color':'#bbb'}},
          {id:'highway_major_inner',type:'line','source-layer':'transportation',minzoom:10,filter:['==',['get','class'],'primary'],paint:{'line-color':'#aaa','line-width':['interpolate',['linear'],['zoom'],10,2,20,20]}},
          {id:'highway_major_casing',type:'line','source-layer':'transportation',paint:{'line-color':'#aaa','line-width':4}},
          {id:'water_name',type:'symbol','source-layer':'water_name',layout:{'text-field':['get','name'],'text-font':['Noto Sans Regular']},paint:{'text-color':'#000'}},
          {id:'unknown',type:'fill','source-layer':'custom',paint:{'fill-color':'#aabbcc'}}
        ]
      };
      this.originalStyle=source;
      this.transformedStyle=options?.transformStyle?.(undefined,source)||source;
    }
  }
  class Bounds {
    constructor(a,b){this.points=[a,b];}
    extend(ll){this.points.push(ll);}
  }
  class Marker {
    constructor(options){this.element=options.element;}
    getLngLat(){return this.ll;}
    setLngLat(ll){this.ll=ll;return this;}
    setPopup(){return this;}
    addTo(map){this.map=map;map.markers ||= [];map.markers.push(this);return this;}
    remove(){if(this.map)this.map.markers=this.map.markers.filter(x=>x!==this);}
  }
  class Popup {setText(){return this;}}
  const document = Object.assign(new Element('document'),{head:new Element('head'),body:new Element('body'),documentElement:new Element('html'),createElement:tag=>new Element(tag)});
  const window = {maplibregl:{Map:FakeMap,LngLatBounds:Bounds,Marker,Popup,NavigationControl:class{}}};
  const scope = {window,document,matchMedia:()=>({matches:false,addEventListener:(name,fn)=>callbacks.theme=fn}),
    MutationObserver:class {constructor(fn){callbacks.mutation=fn;} observe(){}},
    ResizeObserver:class{observe(){} disconnect(){}},setTimeout,clearTimeout,console};
  vm.createContext(scope);
  vm.runInContext(fs.readFileSync(path.join(web, 'remanso-map.js'),'utf8'),scope);
  const host=(slot, data)=>{
    const el=new Element();
    el.dataset={remansoMap:slot,mapConfig:JSON.stringify(data)};el.className='rm-map';
    for(const className of ['rm-map-canvas','rm-map-status','rm-map-hint']){
      const child=new Element();child.className=className;el.append(child);
    }
    return el;
  };
  return {instances,callbacks,document,window,api:window.RemansoMaps,root:new Element(),host};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const data=(items, flags={})=>({center:[59.94,30.31],tripId:1,interactive:true,dayLabels:false,groups:[{label:1,items}],...flags});
const stop=(name,ll,n)=>({name,ll,n,type:'sight'});

test('OpenFreeMap starts first in all cities and switches to the atlas only after failure',async()=>{
  const {instances,window,api,root,host}=fixture();
  const cities=[[59.94,30.31],[55.75,37.61],[55.79,49.12],[54.51,36.26],[45.04,38.98],[38.72,-9.14]];
  const fallbacks=[];
  window.L={};
  window.RemansoAtlas={
    cityAt:ll=>cities.slice(0,4).some(c=>String(c)===String(ll)),
    create(rec,helpers){
      fallbacks.push(rec.data.center);
      return {update(){helpers.ready(rec);},remove(){},resize(){}};
    }
  };
  cities.forEach((center,i)=>root.append(host('hotels-'+i,data([stop('Hotel',center,1)],{mode:'hotels',center}))));
  api.mount(root);await tick();
  assert.equal(instances.length,cities.length);
  for(const map of instances)assert.equal(map.style,'https://tiles.openfreemap.org/styles/positron');
  assert.equal(fallbacks.length,0);
  instances[0].emit('error',{error:Error('style unavailable')});
  instances[0].emit('load');
  assert.ok(instances[0].removed);
  for(const map of instances.slice(1))map.emit('load');
  for(let i=0;i<4;i++)instances[1].emit('error',{tile:{},error:Error('tile unavailable')});
  assert.deepEqual(JSON.parse(JSON.stringify(fallbacks)),cities.slice(0,2));
  api.beforeRender(root);api.mount(root);
});

test('Neither map renderer uses the public OSM tile service',()=>{
  for(const file of ['remanso-map.js','remanso-atlas.js'])
    assert.doesNotMatch(fs.readFileSync(path.join(web,file),'utf8'),/tile\.openstreetmap\.org/);
});

test('MapLibre mounts real points, splits unknown segments, retains canvas and handles theme and teardown',async()=>{
  const {instances,callbacks,document,api,root,host}=fixture();
  const first=data([stop('A',[59.94,30.31],1),stop('B',[59.93,30.30],2),stop('Unknown',null,3),stop('C',[59.92,30.32],4)]);
  const initial=host('route',first);
  root.append(initial);
  api.mount(root);
  await tick();
  assert.equal(instances.length,1);
  const map=instances[0];
  assert.equal(map.style,'https://tiles.openfreemap.org/styles/positron');
  assert.equal(map.options.scrollZoom,true);
  map.emit('load');
  assert.equal(map.markers.length,3);
  assert.ok(map.fitOptions.padding.bottom>map.fitOptions.padding.top);
  const route=JSON.parse(JSON.stringify(map.sources['remanso-route'].data));
  assert.deepEqual(route.features.map(f=>f.geometry.coordinates), [[[30.31,59.94],[30.30,59.93]]]);
  assert.equal(map.markers[2].element.textContent,'4');
  assert.deepEqual(JSON.parse(JSON.stringify(map.markers[0].ll)),[30.31,59.94]);
  assert.equal(initial.querySelector('.rm-map-status').hidden,true);

  api.beforeRender(root);
  root.append(host('route',first));api.mount(root);
  assert.equal(root.children[0],initial);
  assert.equal(instances.length,1);
  assert.equal(map.markers.length,3);
  api.beforeRender(root);
  root.append(host('route',data([stop('D',[59.91,30.33],1)])));api.mount(root);
  assert.equal(instances.length,1);
  assert.equal(map.markers.length,1);
  assert.equal(map.camera.zoom,15);

  document.documentElement['data-theme']='dark';
  callbacks.mutation();
  assert.equal(map.style,'https://tiles.openfreemap.org/styles/dark');
  map.emit('style.load');map.emit('idle');
  assert.equal(map.markers.length,1);
  assert.equal(map.layer.paint['line-color'],'#85B7FF');
  assert.equal(initial.querySelector('.rm-map-status').hidden,true);

  api.beforeRender(root);api.mount(root);
  assert.equal(map.removed,true);
});

// Evaluate the expressions emitted by the style transform against sample tile
// attributes, independently of the network and the tile provider.
function evaluate(expr, properties, vars={}){
  if(!Array.isArray(expr))return expr;
  const [op,...args]=expr, ev=x=>evaluate(x,properties,vars);
  switch(op){
    case 'get':return properties[args[0]]??null;
    case 'coalesce':return args.map(ev).find(v=>v!=null)??null;
    case 'to-string':return String(ev(args[0]));
    case 'downcase':return ev(args[0]).toLowerCase();
    case 'var':return vars[args[0]];
    case 'let':{
      const scope={...vars};
      for(let i=0;i<args.length-1;i+=2)scope[args[i]]=evaluate(args[i+1],properties,scope);
      return evaluate(args.at(-1),properties,scope);
    }
    case 'case':
      for(let i=0;i<args.length-1;i+=2)if(ev(args[i]))return ev(args[i+1]);
      return ev(args.at(-1));
    case '!=':return ev(args[0])!==ev(args[1]);
    case '>=':return ev(args[0])>=ev(args[1]);
    case 'any':return args.some(ev);
    case 'all':return args.every(ev);
    case '!':return !ev(args[0]);
    case 'index-of':return ev(args[1]).indexOf(ev(args[0]));
    default:throw Error('Unknown expression '+op);
  }
}

test('Both themes show Russian labels only and preserve route references, house numbers and icons',async()=>{
  const {api,root,host,instances,document,callbacks}=fixture();
  root.append(host('trip',data([stop('Official venue name',[40.37,49.83],1)])));
  api.mount(root);await tick();
  const map=instances[0];
  function check(){
    const layers=map.transformedStyle.layers;
    for(const id of ['place','road','legacy']){
      const field=layers.find(l=>l.id===id).layout['text-field'];
      assert.equal(evaluate(field,{'name:ru':'Баку',name_en:'Baku',name:'Bakı'}),'Баку');
      assert.equal(evaluate(field,{name_ru:'Тбилиси',name:'Tbilisi'}),'Тбилиси');
      assert.equal(evaluate(field,{name:'1-я Тверская-Ямская улица',name_en:'1st Tverskaya'}),'1-я Тверская-Ямская улица');
      assert.equal(evaluate(field,{'name:ru':'',name:'London',name_en:'London'}),'');
      assert.equal(evaluate(field,{name:'Баку / Baku'}),'');
      assert.equal(evaluate(field,{name:'東京',name_en:'Tokyo'}),'');
    }
    for(const id of ['shield','house','icon']){
      const before=map.originalStyle.layers.find(l=>l.id===id);
      const after=layers.find(l=>l.id===id);
      assert.equal(after,before);
    }
    assert.deepEqual(map.originalStyle.layers[0].layout['text-field'],['coalesce',['get','name_en'],['get','name']]);
  }
  check();
  assert.equal(map.options.locale['NavigationControl.ZoomIn'],'Приблизить');
  map.emit('load');
  assert.equal(map.markers[0].element.title,'Official venue name');
  document.documentElement['data-theme']='dark';callbacks.mutation();
  assert.equal(map.style,'https://tiles.openfreemap.org/styles/dark');
  check();map.emit('style.load');map.emit('idle');
  api.beforeRender(root);api.mount(root);
});

test('Remanso palettes recolor real vector layers while preserving source data, styles and marker semantics',async()=>{
  const {api,root,host,instances,document,callbacks}=fixture();
  root.append(host('trip',data([
    stop('Sight',[40.36,49.83],1),
    {...stop('Food',[40.37,49.83],2),type:'food'},
    {...stop('Walk',[40.38,49.83],3),type:'walk'},
    {...stop('Hotel',[40.39,49.83],4),logi:true,hotel:true,glyph:'H'},
    {...stop('Station',[40.40,49.83],5),logi:true,glyph:'T'},
  ])));
  api.mount(root);await tick();
  const map=instances[0];
  const check=(colors)=>{
    const layer=id=>map.transformedStyle.layers.find(l=>l.id===id);
    const original=id=>map.originalStyle.layers.find(l=>l.id===id);
    assert.equal(map.transformedStyle.sources,map.originalStyle.sources);
    assert.equal(layer('background').paint['background-color'],colors.land);
    assert.equal(layer('water').paint['fill-color'],colors.water);
    assert.equal(layer('park').paint['fill-color'],colors.park);
    assert.equal(layer('building').paint['fill-color'],colors.building);
    assert.equal(layer('building').minzoom,17);
    assert.equal(layer('building').paint['fill-outline-color'],colors.building);
    assert.equal(layer('highway_major_inner').paint['line-color'],colors.road);
    assert.equal(layer('highway_major_inner').paint['line-width'],original('highway_major_inner').paint['line-width']);
    assert.equal(layer('highway_major_inner').filter,original('highway_major_inner').filter);
    assert.equal(layer('highway_major_inner').minzoom,10);
    assert.equal(layer('landcover_wood').paint['fill-pattern'],undefined);
    assert.equal(layer('landcover_wood').paint['fill-opacity'],0.8);
    assert.equal(original('landcover_wood').paint['fill-pattern'],'wood-pattern');
    assert.equal(original('background').paint['background-color'],'#fff');
    assert.equal(layer('road').paint['text-color'],colors.roadText);
    assert.equal(layer('water_name').paint['text-color'],colors.waterText);
    assert.equal(layer('water_name').layout['text-font'],original('water_name').layout['text-font']);
    assert.equal(layer('unknown'),original('unknown'));
  };
  check({land:'#F3F5F7',water:'#B6D7FA',park:'#D6E5D1',building:'#E3E7ED',road:'#FFFFFF',roadText:'#526461',waterText:'#2C6B70'});
  map.emit('load');
  assert.equal(map.layer.paint['line-color'],'#075DD8');
  assert.deepEqual(map.markers.map(m=>m.element.className),[
    'rm-map-pin rm-map-pin-sight','rm-map-pin rm-map-pin-food','rm-map-pin rm-map-pin-walk',
    'rm-map-pin rm-map-pin-food rm-map-logi','rm-map-pin rm-map-pin-move rm-map-logi'
  ]);
  document.documentElement['data-theme']='dark';callbacks.mutation();
  check({land:'#202729',water:'#173B42',park:'#29443B',building:'#2B3436',road:'#3A4547',roadText:'#BAC8C6',waterText:'#91C9CD'});
  map.emit('style.load');map.emit('idle');
  assert.equal(map.layer.paint['line-color'],'#85B7FF');
  assert.equal(map.markers.length,5);
  api.beforeRender(root);api.mount(root);
});

test('Empty trip uses city center without inventing markers; preview does not trap map gestures',async()=>{
  const {api,root,host,instances}=fixture();
  const el=host('trip',data([stop('Unknown',null,1)],{interactive:false}));
  root.append(el);api.mount(root);await tick();
  const map=instances[0];
  map.emit('load');
  assert.equal(map.options.interactive,false);
  assert.equal(map.options.scrollZoom,false);
  assert.equal(map.controls?.length||0,0);
  assert.equal(map.markers?.length||0,0);
  assert.deepEqual(JSON.parse(JSON.stringify(map.camera.center)),[30.31,59.94]);
  assert.equal(el.querySelector('.rm-map-hint').hidden,false);
  api.beforeRender(root);api.mount(root);
});

test('Local coordinates appear immediately; only missing unchanged stops reach web search', async()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const source=html.slice(html.indexOf('function validMapLL('),html.indexOf('function mapView('));
  const calls=[], finishes=[];let renders=0;
  const trip={api:true,apiId:7,destination:'Москва',plan:[{stops:[
    {apiId:1,name:'Красная площадь',loc:'',ll:null,kind:'place'},
    {apiId:2,name:'Другой музей',loc:'',ll:null,kind:'place'},
    {apiId:3,name:'Уже точное место',loc:'',ll:[55.75,37.62],kind:'place'},
    {apiId:4,name:'Заметка',kind:'note',ll:null}
  ]}]};
  const scope={state:{trip},render:()=>renders++,console,api:(path,opts)=>{
    calls.push({path,opts});assert.equal(opts.method,'POST');
    return new Promise(resolve=>finishes.push(resolve));
  }};
  vm.createContext(scope);vm.runInContext(source,scope);
  scope.resolveTripMapLocations(trip);scope.resolveTripMapLocations(trip);
  assert.equal(calls.length,1);
  assert.equal(calls[0].path,'/trips/7/map-locations');
  assert.equal(vm.runInContext('mapLocationRequests.get(mapLocationKey(state.trip)).pending',scope),true);
  finishes[0]([{id:1,title:'Красная площадь',location_name:null,lat:55.754,lon:37.62},
    {id:2,title:'Старое название',location_name:null,lat:55.76,lon:37.6},
    {id:3,title:'Уже точное место',location_name:null,lat:55.8,lon:37.8}]);
  await tick();
  assert.deepEqual(JSON.parse(JSON.stringify(trip.plan[0].stops.map(s=>s.ll))),[[55.754,37.62],null,[55.75,37.62],null]);
  assert.equal(renders,1);
  assert.equal(calls.length,2);
  assert.equal(calls[1].path,'/trips/7/map-locations?web_search=true');
  assert.deepEqual(JSON.parse(JSON.stringify(calls[1].opts.body)),{item_ids:[2]});
  assert.equal(vm.runInContext('mapLocationRequests.get(mapLocationKey(state.trip)).phase',scope),'web');
  scope.resolveTripMapLocations(trip);assert.equal(calls.length,2);
  finishes[1]([{id:2,title:'Другой музей',location_name:null,lat:55.76,lon:37.6}]);await tick();
  assert.deepEqual(JSON.parse(JSON.stringify(trip.plan[0].stops[1].ll)),[55.76,37.6]);
  assert.equal(renders,2);
  // A late GET /trips response must not lose either stage's verified points.
  const staleCopy=JSON.parse(JSON.stringify(trip));staleCopy.plan[0].stops[0].ll=null;
  staleCopy.plan[0].stops[1].ll=null;
  scope.state.trip=staleCopy;scope.resolveTripMapLocations(staleCopy);
  assert.deepEqual(JSON.parse(JSON.stringify(staleCopy.plan[0].stops[0].ll)),[55.754,37.62]);
  assert.deepEqual(JSON.parse(JSON.stringify(staleCopy.plan[0].stops[1].ll)),[55.76,37.6]);
  assert.equal(calls.length,2);
});

test('No paid web search when the first stage resolves every location',async()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const source=html.slice(html.indexOf('function validMapLL('),html.indexOf('function mapView('));
  const trip={api:true,apiId:7,destination:'Москва',plan:[{stops:[{apiId:1,name:'Место',ll:null,kind:'place'}]}]};
  let calls=0;
  const scope={state:{trip},render:()=>{},console,api:async()=>{calls++;return [{id:1,title:'Место',location_name:null,lat:55.75,lon:37.62}]}};
  vm.createContext(scope);vm.runInContext(source,scope);
  scope.resolveTripMapLocations(trip);await tick();scope.resolveTripMapLocations(trip);
  assert.equal(calls,1);
  assert.deepEqual(JSON.parse(JSON.stringify(trip.plan[0].stops[0].ll)),[55.75,37.62]);
});

test('A web search does not launch for a trip after navigating away',async()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const source=html.slice(html.indexOf('function validMapLL('),html.indexOf('function mapView('));
  const trip={api:true,apiId:7,destination:'Москва',plan:[{stops:[{apiId:1,name:'Место',ll:null,kind:'place'}]}]};
  let calls=0,complete;
  const scope={state:{trip},render:()=>{},console,api:()=>{calls++;return new Promise(resolve=>{complete=resolve})}};
  vm.createContext(scope);vm.runInContext(source,scope);
  scope.resolveTripMapLocations(trip);scope.state.trip=null;complete([]);await tick();
  assert.equal(calls,1);
  scope.state.trip=trip;scope.resolveTripMapLocations(trip);assert.equal(calls,2);
  complete([]);await tick();
});
test('MapLibre updates an already visible map as coordinates arrive',async()=>{
  const {api,root,host,instances}=fixture();
  const initial=host('trip',data([stop('A',null,1),stop('B',null,2)],{resolving:true}));
  root.append(initial);api.mount(root);await tick();
  const map=instances[0];map.emit('load');
  assert.equal(map.markers?.length||0,0);
  assert.match(initial.querySelector('.rm-map-hint').textContent,/Уточняем/);
  api.beforeRender(root);
  root.append(host('trip',data([stop('A',[55.75,37.62],1),stop('B',null,2)])));
  api.mount(root);
  assert.equal(root.children[0],initial);
  assert.equal(instances.length,1);
  assert.equal(map.markers.length,1);
  assert.equal(initial.querySelector('.rm-map-hint').textContent,'Без координат: 1');
  api.beforeRender(root);api.mount(root);
});

test('Web lookups run in parallel, respect the API budget, and show each point immediately',async()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const source=html.slice(html.indexOf('function validMapLL('),html.indexOf('function mapView('));
  const stops=Array.from({length:7},(_,i)=>({apiId:i+1,name:'Place '+(i+1),loc:'',ll:null,kind:'place'}));
  const trip={api:true,apiId:9,destination:'Москва',plan:[{stops}]};
  const calls=[],finishes=[];let renders=0;
  const scope={state:{trip},render:()=>renders++,console,api:(path,opts)=>{
    calls.push({path,opts});return new Promise(resolve=>finishes.push(resolve));
  }};
  vm.createContext(scope);vm.runInContext(source,scope);
  scope.resolveTripMapLocations(trip);
  assert.equal(calls[0].opts.body.include_web_budget,true);
  finishes[0]({locations:[],web_search_max_items:5});await tick();
  assert.equal(calls.length,5); // 4 concurrent paid requests, not one batch
  assert.equal(calls[1].opts.timeout,65000);
  finishes[2]([{id:2,title:'Place 2',location_name:null,lat:55.75,lon:37.62}]);await tick();
  assert.deepEqual(JSON.parse(JSON.stringify(stops[1].ll)),[55.75,37.62]);
  assert.equal(stops[0].ll,null);
  assert.equal(calls.length,6); // one new group fills the free slot
  assert.ok(renders>=2);
  for(const n of [1,3,4,5])finishes[n]([]);
  await tick();scope.resolveTripMapLocations(trip);
  assert.equal(calls.length,6); // configured budget prevents more calls
});

test('Navigation cancels queued searches without losing resolved coordinates or restarting paid work',async()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const source=html.slice(html.indexOf('function validMapLL('),html.indexOf('function mapView('));
  const stops=Array.from({length:6},(_,i)=>({apiId:i+1,name:'Place '+(i+1),loc:'',ll:null,kind:'place'}));
  const trip={api:true,apiId:9,destination:'Москва',plan:[{stops}]};
  const calls=[],finishes=[];
  const scope={state:{trip},render:()=>{},console,api:(path,opts)=>{
    calls.push({path,opts});return new Promise(resolve=>finishes.push(resolve));
  }};
  vm.createContext(scope);vm.runInContext(source,scope);
  scope.resolveTripMapLocations(trip);finishes[0]({locations:[],web_search_max_items:6});await tick();
  assert.equal(calls.length,5);
  scope.state.trip=null;
  finishes[1]([{id:1,title:'Place 1',location_name:null,lat:55.75,lon:37.62}]);
  for(const n of [2,3,4])finishes[n]([]);
  await tick();assert.equal(calls.length,5);
  scope.state.trip=trip;scope.resolveTripMapLocations(trip);
  assert.equal(calls.length,7);
  assert.deepEqual(JSON.parse(JSON.stringify(stops[0].ll)),[55.75,37.62]);
  finishes[5]([]);finishes[6]([]);await tick();
});

const readConfig=markup=>JSON.parse(markup.match(/data-map-config="([^"]+)"/)[1].replaceAll('&quot;','"'));
const mapSource=html=>html.slice(html.indexOf('function validMapLL('),html.indexOf('const STOPDESC='));
test('Overview and Route share a selected day and interactive map without redundant controls', async()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const state={day:0};
  const trip={api:true,apiId:7,key:'x7',destination:'Баку',city:'Баку',plan:[
    {stops:[stop('A',[40.36,49.83],1),stop('Unknown',null,2)]},
    {stops:[stop('B',[40.37,49.84],1),stop('C',[40.38,49.85],2)]}
  ]};
  const scope={state,dayItems:(t,i)=>t.plan[i].stops,esc:s=>String(s).replaceAll('"','&quot;')};
  vm.createContext(scope);vm.runInContext(mapSource(html),scope);
  const {api,root,host,instances}=fixture();
  const renderMap=tab=>{
    const markup=scope.viewWorkspaceMap(trip,tab);
    assert.match(markup,/data-remanso-map="workspace"/);
    assert.doesNotMatch(markup,/Карта поездки|data-workspace-map-day|class="legend"|Пунктир|day-map-actions/);
    const config=readConfig(markup);
    assert.equal(config.interactive,true);
    assert.equal(config.mode,'route');
    api.beforeRender(root);root.append(host('workspace',config));api.mount(root);
    return config;
  };
  const config=renderMap('trip');await tick();
  assert.deepEqual(config.groups.map(g=>g.label),[1]);
  assert.equal(config.dayLabels,false);
  const original=root.children[0],map=instances[0];map.emit('load');
  assert.equal(map.markers.length,1);
  assert.deepEqual(renderMap('route').groups.map(g=>g.label),[1]);
  scope.setWorkspaceMapDay(trip,'route','1');
  assert.deepEqual(renderMap('route').groups.map(g=>g.label),[2]);
  assert.deepEqual(renderMap('trip').groups.map(g=>g.label),[2]);
  assert.equal(map.markers.length,2);
  assert.equal(instances.length,1);
  assert.equal(root.children[0],original);
  scope.setWorkspaceMapDay(trip,'trip','0');
  assert.deepEqual(renderMap('route').groups.map(g=>g.label),[1]);
  for(const day of ['all','99','-1','NaN'])scope.setWorkspaceMapDay(trip,'trip',day);
  assert.equal(scope.workspaceMapDay(trip),'0');
  assert.equal(scope.workspaceMapDay({...trip,plan:[]}),'all');
  api.beforeRender(root);api.mount(root);
});

test('Separate trip pages and one planning panel share the trip state',()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const overview=html.slice(html.indexOf('function viewTrip(){'),html.indexOf('/* ---------- идеи и сохранённое ---------- */'));
  assert.match(overview,/viewOverviewRoute\(t\)/);
  assert.match(overview,/Бюджет/);assert.doesNotMatch(overview,/список вещей/i);
  assert.match(overview,/tripBookings\(t\)/);
  assert.doesNotMatch(overview,/ws-ready/);
  const planner=html.slice(html.indexOf('const tripPages='),html.indexOf('function sourceLinks('));
  for (const path of ['plan','route','ideas','tickets','hotels']) assert.ok(planner.includes("'"+path+"'"));
  for (const action of ['viewRoute()', 'viewExplore()', 'viewBookReal(t,key)']) assert.ok(planner.includes(action));
  assert.match(planner,/function singlePage/);
  assert.match(planner,/partContent\(t,key\)/);
  const booking=html.slice(html.indexOf('function viewBookReal('),html.indexOf('function closeBookingDetails('));
  assert.match(booking,/hotelPage\?'Отели':'Транспорт'/);
  assert.match(booking,/const offers=hotelPage\?/);
  assert.doesNotMatch(booking,/viewOverviewRoute|viewEmbeddedMapCard/);
  const scope={state:{day:0},dayItems:(t,i)=>t.plan[i].stops,esc:s=>String(s).replaceAll('"','&quot;'),isDesk:()=>true};
  vm.createContext(scope);vm.runInContext(mapSource(html),scope);
  const trip={apiId:7,key:'x7',city:'Баку',noDates:true,plan:[{title:'Первый день',stops:[stop('Музей',[40.36,49.83],1)]}]};
  const route=scope.viewEmbeddedMapCard(trip,'route','<p>Расписание</p>');
  assert.ok(route.indexOf('Расписание')<route.indexOf('class="day-map"'));
  assert.equal(readConfig(route).groups[0].items.length,1);
});

test('Trip history shows the saved emoji or the automatic destination icon',()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const scope={esc:String};vm.createContext(scope);
  vm.runInContext(html.slice(html.indexOf('const tripListPlanningIcon='),html.indexOf('function tripIconChoices(')),scope);
  assert.match(scope.tripListIcon({automaticIcon:'TR'}),/🇹🇷/);
  assert.match(scope.tripListIcon({automaticIcon:'globe'}),/🌍/);
  assert.match(scope.tripListIcon({automaticIcon:'planning'}),/<svg/);
  assert.match(scope.tripListIcon({automaticIcon:'IT',icon:'🧑‍🚀'}),/🧑‍🚀/);
});

test('Trip filters combine title, overlapping dates, destination countries and tags',()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const scope={tripListName:t=>t.displayTitle,tripFilters:{query:'ИТАЛИЯ',start:'2026-12-10',end:'2026-12-20',countries:new Set(['FR','JP']),tags:new Set(['друзья','работа'])}};
  vm.createContext(scope);
  vm.runInContext(html.slice(html.indexOf('function tripMatchesFilters('),html.indexOf('function tripFilterControls(')),scope);
  const trip={displayTitle:'Италия и Франция',bookingDates:['2026-12-01','2026-12-11'],countryCodes:['IT','FR'],tags:['Друзья']};
  assert.equal(scope.tripMatchesFilters(trip),true);
  assert.equal(scope.tripMatchesFilters({...trip,bookingDates:['2026-12-01','2026-12-09']}),false);
  assert.equal(scope.tripMatchesFilters({...trip,countryCodes:['IT']}),false);
  assert.equal(scope.tripMatchesFilters({...trip,tags:[]}),false);
  assert.equal(scope.tripMatchesFilters({...trip,displayTitle:'Милан'}),false);
});

test('Favorites have transparent buttons over the place photo',()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  assert.match(html,/\.ws-ideas \.idea-place-photo \.bm\.fl\{background:transparent/);
});

test('Ideas map uses only its own list and valid coordinates, not trip stops or route lines',async()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const scope={state:{day:0},esc:s=>String(s).replaceAll('"','&quot;')};
  vm.createContext(scope);vm.runInContext(mapSource(html),scope);
  const city={name:'Другой город'};
  const list=[
    {title:'Музей',lat:'40.36',lon:'49.83',cat:'museum'},
    {title:'Парк',latitude:40.37,longitude:49.84,cat:'nature'},
    {title:'Нет координат',lat:null,lon:null},
    {title:'Некорректно',lat:95,lon:49.85},
    {title:'Пустое',lat:' ',lon:49.85},
    {title:'Ноль',lat:0,lon:0}
  ];
  const markup=scope.viewIdeasMap(city,list);
  assert.match(markup,/class="ideas-map"/);
  assert.match(markup,/data-remanso-map="ideas"/);
  const config=readConfig(markup);
  assert.equal(config.mode,'places');
  assert.equal(config.preview,true);
  assert.match(markup,/rm-map-snippet/);
  assert.equal(config.tripId,'ideas:Другой город');
  assert.deepEqual(config.center,[40.36,49.83]);
  assert.deepEqual(config.groups[0].items.map(i=>i.ll),[[40.36,49.83],[40.37,49.84],null,null,null,null]);
  assert.equal(config.groups[0].items[1].type,'walk');
  assert.match(scope.viewIdeasMap(city,[],'loading'),/Загружаем места/);
  assert.doesNotMatch(scope.viewIdeasMap(city,[]),/data-remanso-map=/);
  assert.equal(readConfig(scope.viewIdeasMap(city,[list[1]])).groups[0].items[0].name,'Парк');
  const {api,root,host,instances,document,callbacks}=fixture();
  root.append(host('ideas',config));api.mount(root);await tick();
  const map=instances[0];map.emit('load');
  assert.equal(map.markers.length,2);
  assert.equal(map.options.scrollZoom,false);
  assert.equal(map.scrollZoom.enabled,false);
  assert.equal(map.dragPan.enabled,false);
  assert.equal(map.getSource('remanso-route'),undefined);
  const original=root.children[0],button=map.controls[0].element.children[0];
  assert.equal(button.children[1].textContent,'Открыть карту');
  original.emit('click',{target:{closest:()=>null}});
  assert.equal(document.body.children[0].children[0].children[0],original);
  assert.equal(map.scrollZoom.enabled,true);
  assert.equal(map.dragPan.enabled,true);
  button.emit('click');
  assert.equal(root.children[0],original);
  assert.equal(map.scrollZoom.enabled,false);
  assert.equal(map.dragPan.enabled,false);
  assert.equal(map.markers[0].element.title,'Музей');
  assert.match(map.markers[0].element.className,/rm-map-idea-pin/);
  assert.equal(map.markers[0].element.textContent,'');
  document.documentElement['data-theme']='dark';callbacks.mutation();map.emit('style.load');map.emit('idle');
  assert.equal(map.markers.length,2);
  assert.equal(map.getSource('remanso-route'),undefined);
  api.beforeRender(root);api.mount(root);
});

test('Draft and ideas share a country-qualified place search and keep external identities',async()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const calls=[];
  const scope={URLSearchParams,ideaCityCountry:c=>c.country,placeKind:()=>'museum',
    ideaCoordinates:p=>p.lat&&p.lon?[p.lat,p.lon]:null,
    api:async url=>{
      calls.push(new URL(url,'http://localhost'));
      return [{id:'wiki_ru_1',source:'wikipedia',title:'Музей',lat:54.52,lon:36.26,desc:'История'},
              {id:'osm_node_2',source:'osm',title:'Без точки',lat:null,lon:null}];
    }};
  vm.createContext(scope);
  vm.runInContext(html.slice(html.indexOf('async function exPlaces('),html.indexOf('async function exOpen(city)')),scope);
  const [place,...others]=await scope.exPlaces({name:'Калуга',country:'Россия'});
  assert.equal(others.length,0);
  assert.equal(place.wiki,'wiki_ru_1');
  assert.equal(place.extract,'История');
  assert.equal(calls[0].searchParams.get('city'),'Калуга');
  assert.equal(calls[0].searchParams.get('country'),'Россия');
  assert.equal(calls[0].searchParams.get('external'),'true');
  await scope.exPlaces({kind:'country',name:'Россия',country:'Россия'});
  assert.equal(calls[1].searchParams.get('country'),'Россия');
  assert.equal(calls[1].searchParams.has('external'),false);
  assert.match(html.slice(html.indexOf('function draftPane('),html.indexOf('function tfBrief(')),/cityPlaceRows\(f.dest,f.country\)/);
});

test('Explore renders a compact map after Add your place and synchronizes its category filter',()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const explore=html.slice(html.indexOf('function ideaPlacePhoto('),html.indexOf('/* ---------- избранное (вкладка'));
  const state={trip:{city:'Баку'},favs:[]};
  const places=[{title:'Музей',lat:40.36,lon:49.83,cat:'museum',photo_s3:'https://photos.example/museum.jpg'},{title:'Парк',lat:40.37,lon:49.84,cat:'nature'}];
  const S={city:{name:'Баку',country:'az'},destination:'Баку',country:'',items:places,status:'done',cat:'all'};
  const scope={state,RemansoPlanner:require("../web/remanso-planner.js"),ex:()=>S,exploreRowSize:2,EX_QUICK:[],exRecent:()=>[],EX_CATS:[['all','Все'],['excursions','Экскурсии'],['museum','Музеи'],['nature','Парки']],EX_TAG:{museum:'Музей',nature:'Природа'},exCode:x=>x,esc:s=>String(s).replaceAll('"','&quot;'),plural:(n,a,b,c)=>n===2?b:c,pic:()=>'',attractionPhoto:x=>'<img src="'+x.photo_s3+'">',bmIcon:()=>'',isFav:()=>false,viewFavs:()=>'<p>Избранное</p>',workspaceTemplates:()=>'<p>Маршруты</p>'};
  const tripsterCalls=[];
  Object.assign(scope,{routePhotoNorm:s=>String(s||'').toLowerCase(),openPlaceCredit:()=>'',
    favKey:x=>x.wiki||x.title,favToItem:f=>({...f.data,title:f.title,wiki:f.place_key})});
  scope.tripsterUI={markup:(key,opts,mode)=>{tripsterCalls.push({key,mode,...opts[0]});return '<p data-test-tripster>Экскурсии и развлечения</p>'}};
  vm.createContext(scope);vm.runInContext(mapSource(html)+explore,scope);
  let markup=scope.viewExplore();
  assert.doesNotMatch(markup,/data-exseg|cityMenu|cityQ|data-excity|data-exquick/);
  assert.match(markup,/jr-filterbox[\s\S]*data-excat="fav"/);
  assert.match(markup,/Подборка на день/);
  assert.doesNotMatch(markup,/NaN|data-explace="\d+"[^>]*role="button"/);
  assert.match(markup,/button type="button" class="jr-open-place">Музей/);
  assert.match(markup,/data-show-ideas-map/);
  assert.match(markup,/Экскурсии и развлечения/);
  assert.equal(tripsterCalls[0].city,'Баку');
  assert.equal(tripsterCalls[0].start_date,null);
  assert.match(html,/\.idea-city-copy\{[^}]*background:transparent;color:var\(--ink\)/);
  assert.ok(markup.indexOf('Добавить своё место')<markup.indexOf('class="ideas-map"'));
  assert.match(html,/height:clamp\(120px,12vw,160px\)/);
  assert.match(html,/height:clamp\(112px,32vw,140px\)/);
  assert.match(html,/remanso-map\.js\?v=/);
  assert.match(html,/remanso-map\.css\?v=/);
  assert.ok(markup.indexOf('class="spots"')<markup.indexOf('class="ideas-map"'));
  assert.doesNotMatch(markup,/data-idea-art=|idea-cover-placeholder|idea-city-art|ideahero/);
  assert.match(markup,/https:\/\/photos.example\/museum.jpg/);
  assert.match(markup,/Фото пока нет/);
  assert.doesNotMatch(markup,/REMANSO · ОТКРЫТИЯ|illustrations\/.*\.svg/);
  assert.equal(readConfig(markup).groups[0].items.length,2);
  S.items.push({title:'Башня',cat:'sight'});
  markup=scope.viewExplore();
  assert.ok(markup.indexOf('data-explace="1"')<markup.indexOf('data-test-tripster'));
  assert.doesNotMatch(markup,/data-explace="2"/); // Missing coordinates.
  assert.equal(readConfig(markup).groups[0].items.length,2);
  assert.equal(tripsterCalls[0].mode,'preview');
  S.cat='excursions';markup=scope.viewExplore();
  assert.match(markup,/data-excat="excursions" aria-pressed="true"/);
  assert.match(markup,/data-test-tripster/);
  assert.doesNotMatch(markup,/data-explace=|class="ideas-map"/);
  assert.doesNotMatch(markup,/data-show-ideas-map/);
  assert.equal(tripsterCalls.at(-1).mode,'expanded');
  S.cat='museum';markup=scope.viewExplore();
  assert.equal(readConfig(markup).groups[0].items.length,1);
  assert.match(markup,/data-explace="0"/);
  assert.doesNotMatch(markup,/data-explace="1"|data-test-tripster/);
  S.cat='fav';
  state.favs=[{city:'Москва',title:'Кремль',place_key:'other',data:{lat:55.75,lon:37.62}}];
  const empty=scope.viewExplore();
  assert.match(empty,/Здесь появятся избранные места/);
  assert.doesNotMatch(empty,/Кремль|data-remanso-map=/);
  state.favs.push({city:'Баку',title:'Парк',place_key:'Парк'},
                  {city:'Баку',title:'Галерея',place_key:'saved',data:{lat:40.35,lon:49.84}});
  const saved=scope.viewExplore();
  assert.match(saved,/data-excat="fav" aria-pressed="true"/);
  assert.match(saved,/Галерея/);
  assert.doesNotMatch(saved,/Кремль|data-exseg|cityMenu/);
  assert.equal(readConfig(saved).groups[0].items.length,2);
  assert.equal(S.cardItems[0],places[1]);
});

function iconSource(html){
  return html.slice(html.indexOf('const TABS='),html.indexOf('/* ---------- десктоп'))+
    html.slice(html.indexOf('function pageIcon('),html.indexOf('function partTabs('));
}
function tutuActions(html){
  return html.slice(html.indexOf('const TUTU_ADVCAKE='),html.indexOf('function pickCard('));
}
function partnerHref(markup){
  return new URL(markup.match(/href="([^"]+)"/)[1].replaceAll('&amp;','&'));
}
test('AdvCake preserves the whole Tutu offer once and only uses fixed reporting labels',()=>{
  const {scope}=bookingFixture();
  const action=vm.runInContext('buyLink',scope);
  for(const [section,mode,url] of [
    ['hotel','hotel','https://hotel.tutu.ru/offers/details?check_in=2027-01-22&room%5B0%5D=2&name=Казань#rates'],
    ['outbound','rail','https://www.tutu.ru/poezda/rasp_d.php?date=22.01.2027&nnst1=2000000&nnst2=2004000'],
    ['return','avia','https://avia.tutu.ru/checkout?ref=ab%2B+c%3D&token=a&token=b&sub1=other#fare']
  ]){
    const item=Object.freeze({url,mode,id:'private',passengers:2});
    const markup=action(item,section),link=partnerHref(markup);
    assert.match(markup,section==='hotel'?/Забронировать на Туту/:/Купить на Туту/);
    assert.match(markup,/noopener noreferrer sponsored/);
    assert.equal(link.origin+link.pathname,'https://go.2038.pro/35ff75c6b5c05b71');
    assert.deepEqual([...link.searchParams],[['erid','2VfnxwifVCL'],['m','2'],['dl',url],
      ['sub1',mode],['sub2',section==='hotel'?'offer':section],['keyword','remanso']]);
    assert.equal(action(item,section),markup);
    assert.equal(action({url:link.href},section),'');
  }
  for(const url of [null,'','javascript:void(0)','//example.org','http://www.tutu.ru/',
     'https://tutu.ru.evil.example','https://eviltutu.ru','https://evil.example@tutu.ru',
     'https://tutu.ru@evil.example','https://tutu.ru:9090/','https://[invalid']){
    assert.equal(action({url},'hotel'),'');
  }
});
test('Chat uses the saved checkout link over the original search result',()=>{
  const {scope,html,trip,hotel,tickets}=bookingFixture();
  vm.runInContext(html.slice(html.indexOf('function hotelCard('),html.indexOf('const TUTU_ADVCAKE='))+
    html.slice(html.indexOf('function pickCard('),html.indexOf('const actualTicket=')),scope);
  const savedHotel={...hotel,url:'https://hotel.tutu.ru/checkout?rate=42'};
  const savedTicket={...tickets[1],url:'https://www.tutu.ru/checkout?train=42'};
  const saved={...trip,hotelChoice:savedHotel,ticketChoice:{outbound:savedTicket}};
  const card=scope.hotelPick(hotel,saved),ticket=scope.pickCard(tickets[1],'outbound',saved);
  assert.equal(partnerHref(card).searchParams.get('dl'),savedHotel.url);
  assert.equal(partnerHref(ticket).searchParams.get('dl'),savedTicket.url);
  assert.match(scope.tutuDisclosure(card+ticket),/Реклама\./);
  savedTicket.booked=true;
  assert.doesNotMatch(scope.pickCard(tickets[1],'outbound',saved),/data-tutu-partner/);
});
test('Selected trip, detail sheet and hotel catalog show the advertiser only with a partner link',()=>{
  const {scope,state,trip,hotel,tickets,seed}=bookingFixture();seed();
  const mark='Реклама. ООО НОВЫЕ ТУРИСТИЧЕСКИЕ ТЕХНОЛОГИИ, ИНН 7724929270, erid: 2VfnxwifVCL';
  assert.doesNotMatch(scope.viewBookReal(trip,'book'),/tutu-disclosure|go\.2038\.pro/);
  const catalog=scope.viewBookReal(trip,'hotels');
  assert.equal(partnerHref(catalog).searchParams.get('sub2'),'catalog');
  assert.ok(catalog.includes(mark));
  state.trip={...trip,hotelChoice:{...hotel,url:'https://hotel.tutu.ru/checkout?rate=1&room=2'},ticketChoice:{outbound:tickets[1]}};
  for(const [page,section,item] of [['book','outbound',tickets[1]],['hotels','hotel',state.trip.hotelChoice]]){
    const saved=scope.viewBookReal(state.trip,page);
    const sheet=scope.bookingDetailsSheet({section,id:item.id,saved:true,signature:scope.bookingSignature(state.trip)});
    for(const view of [saved,sheet]){
      assert.equal(partnerHref(view).searchParams.get('dl'),item.url);
      assert.equal(view.split(mark).length,2);
    }
  }
  scope.TG=true;
  const direct=scope.viewBookReal(state.trip,'book');
  assert.equal(partnerHref(direct).href,tickets[1].url);
  assert.doesNotMatch(direct,/sponsored|tutu-disclosure|go\.2038\.pro/);
});

function bookingFixture(){
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const closeIcon=html.slice(html.indexOf('const remansoCloseIcon='),html.indexOf('const esc='));
  const functions=html.slice(html.indexOf('const bookingSearchCache='),html.indexOf('function closeBookingDetails('));
  const state={busy:false};
  const scope={state,actualHotel:t=>t.hotelChoice?{item:t.hotelChoice}:null,actualTicket:(t,d)=>t.ticketChoice?.[d]?{item:t.ticketChoice[d]}:null,
    fmt:()=>'',esc:s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])),plural:(n,a,b,c)=>n===1?a:c,rub:n=>n+' ₽',
    tkDay:x=>x.slice(0,10),tkTime:x=>x.slice(11,16),durTxt2:m=>m+' мин',tripPills:()=>'<span>Статус брони</span>',
    validMapLL:ll=>Array.isArray(ll)&&ll.length===2&&ll.every(Number.isFinite)&&Math.abs(ll[0])<=85.051129&&Math.abs(ll[1])<=180&&!(ll[0]===0&&ll[1]===0),
    mapMarkup:(data,opts)=>'<div data-remanso-map="'+opts.slot+'" data-map-config="'+JSON.stringify(data).replace(/"/g,'&quot;')+'"></div>',
    BADGE_REC:'<span class="pill">Рекомендуем</span>',URL,TG:false};
  vm.createContext(scope);vm.runInContext(iconSource(html)+closeIcon+tutuActions(html)+functions,scope);
  const trip={apiId:21,city:'Баку',destination:'Баку',days:3,pax:2,bookingDates:['2030-01-01','2030-01-03'],brief:{origin:'Москва'}};
  const tickets=[
    {id:'expensive',mode:'avia',carrier:'Дорогой рейс',price_total:25000,duration_min:150,transfers:0},
    {id:'cheapest',mode:'rail',carrier:'Выгодный поезд',price_total:6000,url:'https://www.tutu.ru/ticket',duration_min:300,transfers:0,from:'Москва',to:'Баку',departure_at:'2030-01-01T07:30',arrival_at:'2030-01-01T12:30',details:'Купе от 3000 ₽',passengers:2},
    {id:'unknown',mode:'avia',carrier:'Без цены',price_total:null,duration_min:60}
  ];
  const hotel={id:'123',name:'Найденный отель',rating:8.9,review_count:87,lat:40.37,lon:49.83,photos:['https://img.example/1.jpg','https://img.example/2.jpg'],stars:4,price_total:20000,nights:2,room_name:'Двухместный номер',address:'Улица 1',breakfast:true,free_cancellation:true,url:'https://hotel.tutu.ru/'};
  scope.trip=trip;scope.hotel=hotel;scope.tickets=tickets;
  return {html,state,scope,trip,hotel,tickets,seed:()=>vm.runInContext(`bookingSearchCache.set(bookingSignature(trip),{sections:{
    hotel:{status:'ready',key:'hotel-key',result:{items:[hotel,{id:'456',name:'Второй отель',price_total:30000,lat:null,lon:49.82}],check_in:'2030-01-01',check_out:'2030-01-03',adults:2}},
    outbound:{status:'partial',key:'out-key',result:{items:tickets}},
    return:{status:'ready',key:'back-key',result:{items:[{id:'return1',mode:'avia',carrier:'Обратный рейс',price_total:9000}]}}
  }})`,scope)};
}
test('Hotel price sort keeps missing prices and other currencies below known RUB prices',()=>{
  const {scope}=bookingFixture();
  const rows=[{price_total:null},{price_total:5,currency:'EUR'},{price_total:6000},{price_total:1200}];
  assert.deepEqual(rows.sort(scope.hotelPriceOrder).map(x=>x.price_total),[1200,6000,null,5]);
});
test('Split ticket search keeps price order until the user prioritizes itinerary fit',()=>{
  const window={RemansoPlanner:require('../web/remanso-planner.js')},handlers={};
  vm.runInNewContext(fs.readFileSync(path.join(web,'remanso-booking.js'),'utf8'),{window});
  const booking=window.RemansoBooking({state:{},esc:String,on:(name,fn)=>handlers[name]=fn,
    actualTicket:()=>null,bookingTicketTile:x=>x.id,bookingStatus:()=>'',render:()=>{},
    bookingDateLabel:x=>x||'',bookingMoney:String,rub:String});
  const trip={apiId:30,bookingDates:['2027-01-22','2027-01-23'],plan:[
    {stops:[{name:'Музей',time:'10:00'}]},{stops:[]}]};
  const rec={sections:{outbound:{result:{items:[
    {id:'cheap',mode:'rail',arrival_at:'2027-01-22T13:00',price_total:1800},
    {id:'early',mode:'rail',arrival_at:'2027-01-22T08:30',price_total:2400}]}}}};
  booking.controls(trip,rec,'tickets');
  const before=booking.columns(trip,rec);
  assert.match(before,/data-bf-act="fit" aria-pressed="false"/);
  assert.ok(before.indexOf('cheap')<before.indexOf('early'));
  handlers.click({stopImmediatePropagation(){},target:{closest:()=>({dataset:{bfAct:'fit'},closest:()=>({dataset:{}})})}});
  const after=booking.columns(trip,rec);
  assert.match(after,/data-bf-act="fit" aria-pressed="true"/);
  assert.ok(after.indexOf('early')<after.indexOf('cheap'));
});
test('Booking screen shows recommended round-trip pair first and keeps alternatives collapsed',()=>{
  const {html,state,scope,trip,tickets,seed}=bookingFixture();
  const empty=scope.viewBookReal(trip);
  assert.match(empty,/bo-single/);
  assert.match(empty,/Ищем на Туту/);
  assert.match(empty,/Обновить предложения/);
  assert.doesNotMatch(empty,/data-say=|data-remanso-map=|Карта поездки/);
  seed();
  const ticketsPage=scope.viewBookReal(trip,'book');
  const hotelsPage=scope.viewBookReal(trip,'hotels');
  assert.doesNotMatch(ticketsPage,/booking-hotel-grid|Отели на карте/);
  assert.doesNotMatch(hotelsPage,/Выгодный поезд|Обратный рейс/);
  const ready=ticketsPage+hotelsPage;
  assert.match(ready,/Выгодный поезд/);
  assert.match(ready,/Обратный рейс/);
  assert.match(ready,/Рекомендуем/);
  assert.doesNotMatch(ready,/Дорогой рейс|Без цены/);
  assert.ok(ready.indexOf('Выгодный поезд')<ready.indexOf('Обратный рейс'));
  assert.ok(ready.indexOf('Обратный рейс')<ready.indexOf('data-booking-toggle="outbound"'));
  assert.match(ready,/data-booking-toggle="outbound" aria-expanded="false"/);
  assert.match(ready,/data-booking-toggle="return" aria-expanded="false"/);
  assert.match(ready,/Часть вариантов недоступна/);
  assert.match(ready,/booking-hotel-grid/);
  assert.match(ready,/Рекомендованный отель/);
  assert.match(ready,/data-remanso-map="booking-hotels"/);
  assert.match(ready,/Отели на карте · 1 из 2/);
  assert.match(ready,/87 отзывов/);
  assert.match(ready,/data-confirm="outbound" data-cid="cheapest"/);
  assert.match(ready,/data-confirm="hotel" data-cid="123"/);
  assert.doesNotMatch(ready,/Купить на Туту/);
  assert.ok(ready.indexOf('Найденный отель')<ready.indexOf('data-remanso-map="booking-hotels"'));
  assert.ok(ready.indexOf('Второй отель')>ready.indexOf('data-remanso-map="booking-hotels"'));
  assert.match(ready,/Второй отель/);
  assert.match(html,/html\.desk \.booking-hotel-grid\{grid-template-columns:repeat\(auto-fill,minmax\(210px,1fr\)\)/);
  assert.match(html,/\.booking-hotel-grid\{display:grid;grid-template-columns:repeat\(2,minmax\(0,1fr\)\)/);
  state.bookingAlt={signature:scope.bookingSignature(trip),outbound:true};
  const expanded=scope.viewBookReal(trip);
  assert.match(expanded,/data-booking-toggle="outbound" aria-expanded="true"/);
  assert.match(expanded,/data-booking-toggle="return" aria-expanded="false"/);
  assert.match(expanded,/Дорогой рейс/);
  assert.match(expanded,/Без цены/);
  const changed=scope.viewBookReal({...trip,bookingDates:['2030-02-01','2030-02-03']});
  assert.doesNotMatch(changed,/Выгодный поезд|Найденный отель|Дорогой рейс/);
  const choices={...trip,ticketChoice:{outbound:{...tickets[0],booked:true}},hotelChoice:{id:'123',name:'Отель выбран'}};
  const booked=scope.viewBookReal(choices,'book')+scope.viewBookReal(choices,'hotels');
  assert.match(booked,/✓ Забронировано/);
  assert.match(booked,/Отель выбран/);
  assert.doesNotMatch(booked,/Найденный отель/);
  assert.doesNotMatch(booked,/data-remanso-map=|Карта поездки/);
  assert.doesNotMatch(html,/addDesktopMapCard\(|addMobileMapShortcut\(/);
});

test('Booking detail windows use actual offer data and remain selectable via current search',()=>{
  const {scope,state,trip,hotel,seed}=bookingFixture();seed();
  state.trip=trip;
  let s={kind:'bookingDetail',signature:scope.bookingSignature(trip),section:'outbound',id:'cheapest',saved:false};
  let details=scope.bookingDetailsSheet(s);
  assert.match(details,/role="dialog"/);
  assert.match(details,/Купе от 3000 ₽/);
  assert.match(details,/2030-01-01, 07:30/);
  assert.match(details,/300 мин/);
  assert.match(details,/data-confirm="outbound" data-cid="cheapest"/);
  assert.match(details,/data-auto-booking/);
  s={...s,section:'hotel',id:'123'};
  details=scope.bookingDetailsSheet(s);
  assert.match(details,/Двухместный номер/);
  assert.match(details,/Улица 1/);
  assert.match(details,/Завтрак включён/);
  assert.match(details,/Бесплатная отмена/);
  assert.match(details,/data-confirm="hotel" data-cid="123"/);
  assert.doesNotMatch(details,/Купить на Туту/);
  assert.match(details,/87 отзывов/);
  assert.match(details,/data-booking-photo="1"/);
  vm.runInContext(`bookingHotelDetailsCache.set(bookingHotelDetailKey(trip,'123'),{status:'ready',data:{photos:['https://img.example/detail.jpg'],rooms:[{name:'Люкс',rates:[{price_total:30000,breakfast:false},{price_total:34000,breakfast:true,free_cancellation:true}]}]}})`,scope);
  details=scope.bookingDetailsSheet(s);
  assert.match(details,/Люкс/);
  assert.match(details,/Без завтрака/);
  assert.match(details,/34000 ₽/);
  assert.match(details,/https:\/\/img.example\/detail.jpg/);
  details=scope.bookingDetailsSheet({...s,photoIndex:1});
  assert.match(details,/Фото 2 из 3/);
  state.trip={...trip,hotelChoice:{...hotel,booked:true}};
  details=scope.bookingDetailsSheet({...s,saved:true});
  assert.match(details,/✓ Забронировано/);
  assert.doesNotMatch(details,/data-confirm="hotel"/);
  assert.match(details,/data-booked="hotel"/);
  assert.match(scope.bookingDetailsSheet({...s,id:'not-found'}),/Предложение недоступно/);
  state.trip={...trip,bookingDates:['2030-02-01','2030-02-03']};
  assert.equal(scope.bookingDetailsSheet(s),'');
});

test('Booking controls open details, save against the provider query, and restore focus on close',async()=>{
  const {html,scope,state,trip,hotel,seed}=bookingFixture();seed();state.trip=trip;
  const handlers={},requests=[],focused=[];
  const chat={apiId:trip.apiId,trip};
  Object.assign(scope,{
    API:true,on:(event,cb)=>handlers[event]=cb,render:()=>{},toast:()=>{},saveChat:()=>{},curChat:()=>chat,toProtoTrip:x=>x,
    document:{querySelector:sel=>({focus:()=>focused.push(sel)}),querySelectorAll:()=>[{dataset:{bookingDetail:'hotel',bookingId:'123'},focus:()=>focused.push('card')}]},
    api:async(url,opt)=>{requests.push([url,opt.body]);if(url.endsWith('/booking-hotel-details'))return {photos:[],rooms:[]};
      return opt.body.kind==='hotel'?{...chat.trip,hotelChoice:{...hotel,check_in:'2030-01-01',check_out:'2030-01-03',adults:2}}:{...chat.trip,ticketChoice:{...chat.trip.ticketChoice,[opt.body.kind]:{id:opt.body.item_id,mode:'rail',price_total:6000,url:'https://www.tutu.ru/ticket'}}}}
  });
  vm.runInContext(html.slice(html.indexOf('function closeBookingDetails('),html.indexOf('/* Внешние ссылки внутри Telegram',html.indexOf('function closeBookingDetails('))),scope);
  const click=(selector,element)=>handlers.click({target:{closest:sel=>sel===selector?element:null,matches:()=>false},stopImmediatePropagation(){}});
  await click('[data-booking-toggle]',{dataset:{bookingToggle:'outbound'}});
  assert.equal(state.bookingAlt.outbound,true);
  await click('[data-booking-toggle]',{dataset:{bookingToggle:'outbound'}});
  assert.equal(state.bookingAlt.outbound,false);
  await click('[data-booking-detail]',{dataset:{bookingDetail:'hotel',bookingId:'123',bookingSaved:'0'}});
  assert.equal(state.sheet.kind,'bookingDetail');
  assert.equal(state.sheet.id,'123');
  assert.equal(focused.at(-1),'.booking-detail-close');
  const confirm={dataset:{confirm:'hotel',cid:'123'},closest:sel=>['.booking-detail-sheet','[data-auto-booking]'].includes(sel)?{}:null};
  await click('[data-confirm]',confirm);
  assert.equal(requests.length,2);
  assert.equal(requests[0][0],'/trips/21/booking-hotel-details');
  assert.equal(requests[0][1].search_key,'hotel-key');
  assert.equal(requests[1][0],'/trips/21/choice');
  assert.equal(requests[1][1].search_key,'hotel-key');
  assert.equal(requests[1][1].item_id,'123');
  assert.equal(state.sheet.saved,true);
  assert.match(scope.bookingDetailsSheet(state.sheet),/В плане/);
  assert.match(scope.bookingDetailsSheet(state.sheet),/2030-01-01/);
  handlers.keydown({key:'Escape',preventDefault(){},stopImmediatePropagation(){}});
  assert.equal(state.sheet,null);
  assert.equal(focused.at(-1),'card');
  await click('[data-confirm]',{dataset:{confirm:'outbound',cid:'cheapest'},closest:sel=>sel==='[data-auto-booking]'?{}:null});
  assert.equal(requests.at(-1)[1].search_key,'out-key');
  assert.equal(state.sheet,null);
  assert.equal(state.trip.ticketChoice.outbound.id,'cheapest');
  assert.match(scope.viewBookReal(state.trip),/Купить на Туту/);
});

test('Booking search polls independently and rejects responses for the previous trip dates',async()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const source=html.slice(html.indexOf('const bookingSearchCache='),html.indexOf('function bookingStatus('));
  const state={tab:'book',trip:{apiId:9,destination:'Казань',brief:{origin:'Москва'},bookingDates:['2030-01-01','2030-01-03']}};
  let resolve,requests=0,rendered=0;
  const scope={state,API:true,api:()=>{requests++;return new Promise(r=>resolve=r)},render:()=>rendered++,setTimeout:()=>{}};
  vm.createContext(scope);vm.runInContext(source,scope);
  const before=state.trip;
  scope.ensureBookingSearch(before);
  scope.ensureBookingSearch(before);
  assert.equal(requests,1);
  state.trip={...before,bookingDates:['2030-02-01','2030-02-03']};
  resolve({hotel:{status:'ready',result:{items:[{id:1}]}}});
  await new Promise(r=>setImmediate(r));
  assert.equal(scope.bookingRecord(before),undefined);
  assert.equal(scope.bookingRecord(state.trip),undefined);
  assert.equal(rendered,0);
});

test('Unchanged provider responses preserve the map until the slow state or new data arrives',async()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const trip={apiId:5,destination:'Петербург',bookingDates:['2030-01-02','2030-01-04']};
  let now=0,painted=0,next,status='loading';
  const scope={state:{trip,tab:'hotels'},API:true,Date:{now:()=>now},document:{},
    api:async()=>({hotel:{status}}),setTimeout:cb=>{next=cb},render:()=>painted++};
  vm.createContext(scope);
  vm.runInContext(html.slice(html.indexOf('const bookingSearchCache='),html.indexOf('function bookingView(')),scope);
  scope.ensureBookingSearch(trip);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(painted,1);
  now=5000;await next();
  assert.equal(painted,1);
  now=13000;await next();
  assert.equal(painted,2);
  assert.match(scope.bookingStatus(scope.bookingRecord(trip),'hotel'),/дольше обычного/);
  status='ready';await next();
  assert.equal(painted,3);
  assert.equal(scope.bookingStatus(scope.bookingRecord(trip),'hotel'),'');
});

test('Header theme choice honors system default, persists the override, and updates all toggle icons',()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const source=html.slice(html.indexOf('const themeMedia='),html.indexOf('const esc='));
  const media={matches:true,addEventListener:(type,f)=>media.change=f},saved={};
  const buttons=[{},{}].map(b=>({...b,setAttribute(key,val){this[key]=val}}));
  const scope={matchMedia:()=>media,document:{documentElement:{dataset:{}},querySelectorAll:()=>buttons},localStorage:{setItem(k,v){saved[k]=v}},on:()=>{},AC:{signal:{}}};
  vm.createContext(scope);vm.runInContext(source,scope);
  assert.equal(buttons[0]['aria-pressed'],'true');
  assert.equal(buttons[0].title,'Светлая тема');
  scope.setAppTheme('light');
  assert.equal(saved.remanso_theme,'light');
  assert.equal(scope.document.documentElement.dataset.theme,'light');
  assert.equal(buttons[1].title,'Тёмная тема');
  media.matches=false;media.change();media.matches=true;media.change();
  assert.equal(scope.document.documentElement.dataset.theme,'light');
  scope.setAppTheme('dark');
  assert.equal(saved.remanso_theme,'dark');
  assert.equal(buttons[0]['aria-pressed'],'true');
  assert.match(html,/localStorage.getItem\("remanso_theme"\)/);
});

test('Map overlay works without native dialog support, retains the live map, and restores its slot',async()=>{
  const {api,root,host,instances,document}=fixture();
  const shell=document.createElement('main'),alreadyInert=document.createElement('aside');
  alreadyInert.inert=true;
  document.body.append(shell,alreadyInert);
  const create=document.createElement;
  document.createElement=tag=>{if(tag==='dialog')throw Error('Native dialog unavailable');return create(tag)};
  const original=host('workspace',data([stop('A',[40.36,49.83],1)]));
  root.append(original);api.mount(root);await tick();
  const map=instances[0];map.emit('load');
  const button=map.controls[0].element.children[0];
  assert.equal(map.controls[0].position,'top-right');
  assert.equal(map.controls[1].position,'top-right');
  assert.equal(map.controls[1].control.constructor.name,'NavigationControl');
  assert.equal(button['aria-label'],'Открыть увеличенную карту');
  original.requestFullscreen=()=>{throw Error('Map overlay must not use browser fullscreen')};
  button.emit('click');
  const overlay=document.body.children[2],dialog=overlay.children[0],slot=root.children[0];
  assert.equal(overlay.className,'rm-map-overlay');
  assert.equal(dialog['aria-modal'],'true');
  assert.equal(dialog.children[0],original);
  assert.equal(shell.inert,true);
  assert.notEqual(slot,original);
  assert.equal(slot.style.visibility,'hidden');
  assert.equal(button['aria-pressed'],'true');
  // The app can render again while the overlay is open.
  api.beforeRender(root);root.append(host('workspace',data([stop('B',[40.37,49.84],1)])));api.mount(root);
  assert.equal(root.children[0],slot);
  assert.equal(dialog.children[0],original);
  assert.equal(instances.length,1);
  assert.equal(map.markers[0].element.title,'B');
  document.emit('keydown',{key:'Escape'});
  assert.equal(root.children[0],original);
  assert.equal(button['aria-pressed'],'false');
  assert.equal(button.focused,true);
  assert.equal(document.body.children.length,2);
  assert.equal(shell.inert,false);
  assert.equal(alreadyInert.inert,true);
  button.emit('click');
  const popup=document.body.children[2];
  // Dragging from the map to the backdrop or touching the dialog frame does not dismiss it.
  popup.emit('pointerdown',{target:original});
  popup.emit('click',{target:popup});
  assert.equal(document.body.children.length,3);
  popup.emit('pointerdown',{target:popup.children[0]});
  popup.emit('click',{target:popup.children[0]});
  assert.equal(document.body.children.length,3);
  popup.emit('pointerdown',{target:popup});
  popup.emit('click',{target:popup});
  assert.equal(root.children[0],original);
  assert.equal(document.body.children.length,2);
  button.emit('click');
  api.beforeRender(root);api.mount(root);
  assert.equal(document.body.children.length,2);
  assert.equal(shell.inert,false);
  assert.equal(map.removed,true);
});

test('Minimal map defers minor roads, architecture and small labels without removing geographic data',async()=>{
  const {api,root,host,instances}=fixture();
  root.append(host('workspace',data([])));api.mount(root);await tick();
  const map=instances[0];
  const layers=[
    {id:'water',type:'fill','source-layer':'water'},
    {id:'highway_major_inner',type:'line','source-layer':'transportation',minzoom:11},
    {id:'highway_minor',type:'line','source-layer':'transportation',minzoom:8},
    {id:'highway_path',type:'line','source-layer':'transportation'},
    {id:'railway',type:'line','source-layer':'transportation',minzoom:13},
    {id:'building',type:'fill','source-layer':'building',minzoom:12},
    {id:'highway-name-major',type:'symbol','source-layer':'transportation_name'},
    {id:'highway_name_other',type:'symbol','source-layer':'transportation_name'},
    {id:'label_other',type:'symbol','source-layer':'place'},
    {id:'place_other',type:'symbol','source-layer':'place',maxzoom:14},
    {id:'place_city',type:'symbol','source-layer':'place'},
    {id:'highway-name-path',type:'symbol','source-layer':'transportation_name',maxzoom:16},
    {id:'highway_minor',type:'line','source-layer':'transportation',minzoom:18},
  ];
  const style={version:8,sources:{},layers};
  const result=map.styleOptions.transformStyle(undefined,style).layers;
  assert.deepEqual(Array.from(result.slice(0,11),l=>l.minzoom??0),[0,11,16,16,16,17,14,16,12,12,0]);
  assert.equal(result[11].layout.visibility,'none');
  assert.equal(result[11].maxzoom,16);
  assert.equal(result[12].minzoom,18);
  assert.equal(layers[2].minzoom,8);
  assert.equal(layers[5].minzoom,12);
  assert.equal(result.length,layers.length);
  api.beforeRender(root);api.mount(root);
});

test('Hotel map uses clickable price pins with selected/recommended highlights and no route lines',async()=>{
  const {instances,api,root,host}=fixture();
  root.append(host('booking-hotels',data([
    {...stop('Лучший отель',[55.75,37.61],1),hotelId:'a',featured:true,saved:true,price:'5000 ₽'},
    {...stop('Другой',[55.76,37.62],2),hotelId:'b',price:'7000 ₽'},
    {...stop('Без координат',null,3),hotelId:'c'}
  ],{mode:'hotels'})));
  api.mount(root);await tick();const map=instances[0];map.emit('load');await tick();
  assert.equal(map.getSource('remanso-route'),undefined);
  assert.equal(map.markers.length,2);
  assert.equal(map.markers[0].element.tag,'button');
  assert.equal(map.markers[0].element.dataset.bookingDetail,'hotel');
  assert.equal(map.markers[0].element.dataset.bookingId,'a');
  assert.equal(map.markers[0].element.textContent,'5000 ₽');
  assert.match(map.markers[0].element.className,/featured saved/);
  assert.match(map.markers[1].element.className,/atlas-compact/);
  map.project=([x,y])=>({x:x*10000,y:y*10000});
  map.emit('zoomend');
  assert.doesNotMatch(map.markers[1].element.className,/atlas-compact/);
});

test('Ideas no longer render or request generated city covers; place photos remain',()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const code=html.slice(html.indexOf('function ideaPlacePhoto('),html.indexOf('function viewExplore('));
  const scope={esc:s=>String(s).replaceAll('"','&quot;'),attractionPhoto:(p,lazy)=>`<img src="${p.photo_s3||p.photo}" data-lazy="${lazy}">`};
  vm.createContext(scope);vm.runInContext(code,scope);
  assert.match(scope.ideaPlacePhoto({photo:'https://photos.example/photo.jpg'},false),/photo.jpg" data-lazy="false"/);
  assert.match(scope.ideaPlacePhoto({photo_s3:'https://photos.example/s3.jpg'},true),/s3.jpg" data-lazy="true"/);
  assert.match(scope.ideaPlacePhoto({}),/Фото пока нет/);
  assert.doesNotMatch(scope.ideaPlacePhoto({}),/<img/);
  assert.doesNotMatch(html,/ideaArt|idea-cover|idea-city-art|idea-city-hero|ideahero|data-idea-art|mountIdeaArtwork|\/illustrations\/resolve/);
});


test('Selected hotel and tickets appear once on their actual itinerary dates', () => {
  const html = fs.readFileSync(path.join(web, 'index.html'), 'utf8');
  const scope = {CITIES:{x1:{flights:[], hotels:[]}}, hm:s=>{const [h,m]=s.split(':').map(Number);return h*60+m;},
    bookingLocationLabel:p=>p?.name||'',validMapLL:p=>Array.isArray(p)&&p.every(Number.isFinite),mm:m=>[Math.floor(m/60),m%60].map(n=>String(n).padStart(2,'0')).join(':'),durMin:()=>60,dist:()=>5};
  vm.createContext(scope);
  vm.runInContext(html.slice(html.indexOf('function dayItems('), html.indexOf('function tipsFor(')), scope);
  const t={api:true,key:'x1',bookingDates:['2026-12-10','2026-12-12'],plan:[{stops:[]},{stops:[]},{stops:[]}],
    hotelChoice:{id:'h',name:'Hotel',lat:55,lon:37,check_in:'2026-12-10',check_out:'2026-12-12'},
    ticketChoice:{outbound:{id:'r',mode:'rail',number:'42',from:{name:'A'},to:{name:'B'},departure_at:'2026-12-10T08:00:00',arrival_at:'2026-12-10T12:00:00'}}};
  assert.deepEqual(Array.from(scope.dayItems(t,0),x=>x.name),['Прибытие: B','Заселение: Hotel']);
  assert.equal(scope.dayItems(t,1).length,0);
  assert.equal(scope.dayItems(t,2).length,0);
  t.hotelChoice={...t.hotelChoice,id:'new',name:'New'};
  assert.equal(scope.dayItems(t,0).filter(x=>x.h).length,1);
  assert.equal(scope.dayItems(t,0).find(x=>x.h).name,'Заселение: New');
  t.plan[0].stops=[{name:'Sight',time:'10:00',dur:'1 ч',ll:null}];
  assert.equal(scope.dayItems(t,0).find(x=>x.name==='Sight').time,'12:45');
  t.ticketChoice.return={id:'b',mode:'rail',from:{name:'B'},to:{name:'A'},departure_at:'2026-12-10T14:30:00',arrival_at:'2026-12-10T19:00:00'};
  assert.equal(scope.dayItems(t,0).find(x=>x.name==='Sight').unscheduled,true);
  t.plan[0].stops=[];
  delete t.ticketChoice.return;
  Object.assign(t.ticketChoice.outbound,{mode:'avia',arrival_at:'2026-12-10T23:50'});
  assert.equal(scope.dayItems(t,0)[0].name,'Прилёт: B');
  assert.equal(scope.dayItems(t,1)[0].time,'01:05');
  assert.equal(scope.dayItems(t,1)[0].name,'Заселение: New');
  t.noDates=true;
  assert.equal(scope.dayItems(t,0).length,0);
});

test('Route has a single detailed daily view with no alternative schedule or calendar',()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const route=html.slice(html.indexOf('function viewRoute(){'),html.indexOf('/* ---------- брони ---------- */'));
  assert.doesNotMatch(route,/dayHead\+preview/);
  assert.match(route,/route-detail-preview/);
  assert.match(route,/sched route-sortable/);
  assert.match(route,/data-day=/);
  assert.doesNotMatch(html,/routeClean|routeDetail|routeCalendar|viewRouteCalendar|Только расписание|Открыть календарь всех дней/);
});
test('Free-form chat shows neutral waiting and place cards can be added',()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  assert.match(html,/const heavy=!!\(extra\?\.fromForm\|\|extra\?\.parameterUpdate\)/);
  const scope={validMapLL:p=>p.every(Number.isFinite),routePhotoNorm:s=>s.toLowerCase(),ideaPlacePhoto:()=>'',esc:String,state:{busy:false}};
  vm.createContext(scope);
  vm.runInContext(html.slice(html.indexOf('function chatPlaceCards('),html.indexOf('function viewChat(){')),scope);
  const m={places:[{id:'chat:1',title:'Музей',lat:55,lon:37,city:'Москва',url:'https://example.com'},{id:'bad',title:'Пропустить',lat:null,lon:null}]};
  const markup=scope.chatPlaceCards(m,{api:true,plan:[]});
  assert.match(markup,/chat-place-results/);assert.match(markup,/На карте/);assert.match(markup,/Музей/);assert.match(markup,/data-chat-place="chat:1"/);assert.doesNotMatch(markup,/Пропустить/);
  const restaurants={places:[{id:'chat:food1',title:'DUO',category:'food',lat:55,lon:37},{id:'chat:food2',title:'MIO',category:'food',lat:55.1,lon:37.1}]};
  const foods=scope.chatPlaceCards(restaurants,{api:true,plan:[]});
  assert.equal((foods.match(/data-chat-place=/g)||[]).length,2);
  assert.match(foods,/DUO/);assert.match(foods,/MIO/);assert.match(foods,/Еда и напитки/);
  assert.match(scope.chatPlaceCards(m,{api:true,plan:[{stops:[{name:'Музей'}]}]}),/Уже в маршруте/);
});

test('Overview puts selected tickets and hotel in separate booking panels',()=>{
  const html=fs.readFileSync(path.join(web,'index.html'),'utf8');
  const scope={esc:String,tkDay:x=>x,tkTime:x=>x,bookingLocationLabel:String,rub:x=>x+' ₽',fmt:()=> '19 дек.'};
  vm.createContext(scope);
  vm.runInContext(iconSource(html)+html.slice(html.indexOf('function bookingPhotos('),html.indexOf('function bookingHotelMedia('))+html.slice(html.indexOf('function offerAmount('),html.indexOf('// Site pages have durable addresses')),scope);
  const markup=scope.tripBookings({ticketChoice:{outbound:{carrier:'Аврора',departure_at:'2026-12-19',arrival_at:'2026-12-19',from:'Москва',to:'Петербург',price_total:2689,booked:true},return:{carrier:'ФПК',booked:false}},hotelChoice:{name:'TerraPlace Hotel',price_total:10651}});
  const tickets=markup.slice(markup.indexOf('aria-label="Транспорт"'),markup.indexOf('aria-label="Проживание"'));
  const hotel=markup.slice(markup.indexOf('aria-label="Проживание"'));
  assert.match(tickets,/Аврора/);assert.match(tickets,/ФПК/);assert.match(tickets,/1 из 2 подтверждено/);
  assert.doesNotMatch(tickets,/TerraPlace/);assert.match(hotel,/TerraPlace Hotel/);assert.match(hotel,/Отель выбран/);assert.doesNotMatch(hotel,/Аврора/);
  assert.doesNotMatch(markup,/Билеты и отель/);
  assert.match(scope.tripBookings({}),/Билеты пока не выбраны/);assert.match(scope.tripBookings({}),/Отель пока не выбран/);
});

test('Overnight tickets fill transit days and baggage advice stays out of error counts', () => {
  const html = fs.readFileSync(path.join(web, 'index.html'), 'utf8');
  const scope = {state:{day:0},tkTime:s=>s.slice(11,16),esc:String,plural:(n,s)=>s,on:()=>{}};
  vm.runInNewContext(html.slice(html.indexOf('function luggageAdvice('),html.indexOf('function viewRoute(')),scope);
  const ticket={departure_at:'2027-01-04T19:16+03:00',arrival_at:'2027-01-05T07:50+03:00',number:'128М'};
  const t={bookingDates:['2027-01-04','2027-01-06'],ticketChoice:{outbound:ticket},
    schedule:{warnings:[{day:1,code:'LUGGAGE_UNCONFIRMED',hard:false}]}};
  assert.match(scope.travelDay(t,0).summary,/19:16.*128М/);
  assert.equal(scope.travelDay(t,1),null);
  t.ticketChoice={return:ticket};
  assert.equal(scope.travelDay(t,0),null);
  assert.match(scope.travelDay(t,1).summary,/07:50/);
  const notice=scope.scheduleWarnings(t,[]);
  assert.match(notice,/data-luggage/);
  assert.doesNotMatch(notice,/ошибк|data-issues/);
  t.schedule.warnings.push({day:1,code:'CONFLICT',hard:true,message:'Конфликт'});
  assert.match(scope.scheduleWarnings(t,[]),/1 ошибка/);
});
