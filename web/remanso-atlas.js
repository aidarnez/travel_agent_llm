/* WebGL-independent map. Local vector layers are drawn in Web Mercator and
   share Leaflet's projection with the itinerary, markers and point picker. */
(() => {
  'use strict';
  const cities = {kzn:[2605,1278],spb:[2391,1189],msk:[2474,1278],klg:[2459,1303]};
  const cache = new Map();
  async function load(city) {
    if(!cache.has(city))cache.set(city,(async()=>{
      const res=await fetch('/maps/'+city+'.bin');
      if(!res.ok)throw Error('Missing local layer');
      const data=await new Response(res.body.pipeThrough(new DecompressionStream('gzip'))).json();
      return data.tiles.map(([z,x,y,paths,labels])=>{
        const size=2**(12-z);
        return {x:x*size,y:y*size,size,paths:paths.map(s=>new Path2D(s)),labels};
      });
    })().catch(e=>{cache.delete(city);throw e}));
    return cache.get(city);
  }
  function draw(canvas,coords,city,tiles,dark) {
    const dpr=Math.min(devicePixelRatio,2);
    canvas.width=canvas.height=256*dpr;
    const c=canvas.getContext('2d');
    const scale=2**(coords.z-12),x=coords.x/scale,y=coords.y/scale;
    const [ox,oy]=cities[city], unit=scale/16;
    const visible=tiles.filter(t=>t.x<x+1/scale&&t.x+t.size>x&&t.y<y+1/scale&&t.y+t.size>y);
    c.scale(dpr,dpr);
    c.fillStyle=dark?'#262626':'#f3f1ec';
    c.fillRect(0,0,256,256);
    c.save();
    c.translate((ox-x)*256*scale,(oy-y)*256*scale);
    c.scale(unit,unit);
    c.lineJoin=c.lineCap='round';
    const width=Math.min(2,Math.max(.7,Math.sqrt(scale/4)));
    function paint(i,color,px=0) {
      c.fillStyle=c.strokeStyle=color;
      c.lineWidth=px*width/unit;
      for(const tile of visible)px?c.stroke(tile.paths[i]):c.fill(tile.paths[i],'evenodd');
    }
    paint(0,dark?'#274b40':'#d7eacb');
    paint(1,dark?'#174b69':'#b0d8f8');
    paint(2,dark?'#565656':'#d6d2cc',1.8);
    for(const i of [3,4,5])paint(i,dark?'#373737':'#e4dfd5',[0,0,0,3.8,5.8,7.6][i]);
    for(const i of [3,4,5])paint(i,dark?'#515151':'#fff',[0,0,0,2.7,4.6,6.1][i]);
    c.restore();
    const used=[];
    c.font='500 11px "Source Sans 3", sans-serif';
    c.textAlign='center';c.textBaseline='middle';
    for(const tile of visible)for(const [label,x1,y1,x2,y2] of tile.labels){
      const a=(x1+x2)/2*unit+(ox-x)*256*scale, b=(y1+y2)/2*unit+(oy-y)*256*scale;
      const angle=Math.atan((y2-y1)/(x2-x1||.01)), w=c.measureText(label).width/2+5;
      const dx=Math.abs(w*Math.cos(angle))+7,dy=Math.abs(w*Math.sin(angle))+7;
      if(a<dx||b<dy||a>256-dx||b>256-dy||used.some(([u,v,name])=>name===label||Math.hypot(a-u,b-v)<78))continue;
      used.push([a,b,label]);
      c.save();c.translate(a,b);c.rotate(angle);
      c.lineWidth=3;c.strokeStyle=dark?'#262626':'#ffffffdc';c.strokeText(label,0,0);
      c.fillStyle=dark?'#dedede':'#687582';c.fillText(label,0,0);c.restore();
    }
  }

  function create(rec,helpers) {
    const L=window.L;
    const allow=!!rec.data.interactive;
    const m=L.map(rec.canvas,{zoomControl:false,attributionControl:false,zoomSnap:.25,
      minZoom:2,maxZoom:18,zoomAnimation:false,fadeAnimation:false,markerZoomAnimation:false,
      scrollWheelZoom:false,boxZoom:false,keyboard:allow,dragging:allow,touchZoom:allow,doubleClickZoom:allow});
    const overlays=L.layerGroup().addTo(m);
    let stopped=false;
    const credits=L.control.attribution({prefix:false}).addTo(m);
    credits.addAttribution('<a href="https://openfreemap.org/" target="_blank" rel="noopener">OpenFreeMap</a> · <a href="https://openmaptiles.org/" target="_blank" rel="noopener">© OpenMapTiles</a> · <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">© OpenStreetMap</a>');
    const base=L.gridLayer({noWrap:true,keepBuffer:1});
    const unavailable='Карта местности недоступна. Показаны точки по координатам.';
    function checkCoverage(){
      if(stopped||!base.getContainer())return;
      const bounds=rec.canvas.getBoundingClientRect();
      const visible=Array.from(base.getContainer().querySelectorAll('.leaflet-tile')).filter(tile=>{
        const r=tile.getBoundingClientRect();
        return r.right>bounds.left&&r.bottom>bounds.top&&r.left<bounds.right&&r.top<bounds.bottom;
      });
      if(visible.length&&visible.every(tile=>tile.dataset.missing)){
        rec.hint.textContent=unavailable;rec.hint.hidden=false;
      }else if(rec.hint.textContent===unavailable)helpers.ready(rec);
    }
    const retry=()=>{if(!stopped)helpers.retry(rec)};
    window.addEventListener('online',retry);
    base.on('load',checkCoverage);
    m.on('moveend',checkCoverage);
    base.createTile=function(coords,done){
      // At overview zoom one Leaflet tile can intersect several local tiles.
      const factor=2**(coords.z-12);
      const city=factor>=.125 && window.DecompressionStream && Object.keys(cities).find(k=>{
        const [x,y]=cities[k];
        return coords.x+1>x*factor&&coords.x<(x+4)*factor&&coords.y+1>y*factor&&coords.y<(y+4)*factor;
      });
      const tile=document.createElement('div');
      function missing(){
        tile.dataset.missing='1';
        if(!stopped)done(null,tile);
      }
      // Leaflet registers the tile only after createTile returns.
      if(!city)queueMicrotask(missing);
      else load(city).then(tiles=>{
        if(stopped)return;
        const el=document.createElement('canvas');
        draw(el,coords,city,tiles,rec.style==='dark');
        tile.append(el);
        done(null,tile);
      }).catch(missing);
      return tile;
    };
    base.addTo(m);
    const expand=helpers.fullscreenControl(rec);
    if(allow){
      const ctrl=L.control({position:'topright'});
      ctrl.onAdd=()=>{const el=expand.onAdd();L.DomEvent.disableClickPropagation(el);return el};
      ctrl.addTo(m);
      L.control.zoom({position:'topright',zoomInTitle:'Приблизить',zoomOutTitle:'Отдалить'}).addTo(m);
      m.on('click',e=>{
        if(rec.data.pickPoint)document.dispatchEvent(new CustomEvent('remanso:pick-point',{detail:{lat:e.latlng.lat,lon:e.latlng.lng}}));
      });
    }
    function interact(){
      const enabled=allow&&(!rec.data.preview||rec.fullscreen);
      for(const handler of ['dragging','keyboard','doubleClickZoom','touchZoom','scrollWheelZoom']){
        m[handler][enabled?'enable':'disable']();
      }
      rec.canvas.classList.toggle('atlas-expanded',!!rec.fullscreen);
    }
    let fittedSize='';
    function fit(){
      fittedSize=rec.canvas.clientWidth+'x'+rec.canvas.clientHeight;
      const pts=helpers.points(rec.data).map(p=>p.ll);
      if(!pts.length)m.setView(rec.data.center||[0,0],rec.data.center?13:2);
      else m.fitBounds(pts,{maxZoom:16,paddingTopLeft:[32,30],paddingBottomRight:[53,38],animate:false});
    }
    const prices=[],stops=[];
    function arrangeNames(){
      if(!stops.length)return;
      const {x:w,y:h}=m.getSize();
      const pins=stops.map(s=>m.latLngToContainerPoint(s.node.getLatLng()));
      const used=pins.map(({x,y})=>[x-15,y-15,x+15,y+15]);
      used.push([w-145,0,w,52],[w-52,0,w,135]);
      stops.forEach(({label},i)=>{
        if(!label)return;
        const {x,y}=pins[i];
        label.hidden=true;
        if(x<0||y<0||x>w||y>h||w<310)return;
        for(const [dx,dy] of [[17,-17],[-141,-17],[-62,18],[-62,-52]]){
          const a=x+dx,b=y+dy,r=a+124,t=b+34;
          if(a<5||b<5||r>w-5||t>h-18||used.some(([l,u,v,z])=>a<v&&r>l&&b<z&&t>u))continue;
          used.push([a,b,r,t]);
          label.style.left=dx+'px';label.style.top=dy+'px';
          label.style.textAlign=dx===17?'left':dx===-141?'right':'center';
          label.hidden=false;
          break;
        }
      });
    }
    m.on('moveend resize',arrangeNames);
    function arrangePrices(){
      helpers.arrangeHotelPrices(prices,node=>m.latLngToContainerPoint(node.getLatLng()));
    }
    m.on('zoomend resize',arrangePrices);
    function update(){
      const data=rec.data;
      prices.length=0;
      stops.length=0;
      overlays.clearLayers();
      if(rec.applied!==rec.signature){fit();rec.applied=rec.signature}
      const colors=rec.style==='dark'?['#82b9ff','#ddadff','#ffbf85']:['#1069ef','#8054c4','#d66a36'];
      data.groups.forEach((group,i)=>helpers.lines({...data,groups:[group]}).features.forEach(f=>{
        const ll=f.geometry.coordinates.map(([lon,lat])=>[lat,lon]);
        L.polyline(ll,{interactive:false,color:rec.style==='dark'?'#192537':'#fff',weight:5,opacity:.88}).addTo(overlays);
        L.polyline(ll,{interactive:false,color:colors[data.dayLabels?i%3:0],weight:2.7,dashArray:'6 5',opacity:.98}).addTo(overlays);
      }));
      const seen=new Set();
      for(const [index,group] of data.groups.entries())for(const item of group.items){
        if(!helpers.validLL(item.ll))continue;
        if(item.logi&&seen.has(item.ll.join()))continue;
        seen.add(item.ll.join());
        const marker=helpers.pin(data,group,item);
        if(data.dayLabels&&!item.logi){
          marker.style.background=colors[index%3];
          marker.style.color=rec.style==='dark'?'#0c2036':'#fff';
          if(item!==group.items.find(x=>!x.logi&&helpers.validLL(x.ll)))marker.classList.add('atlas-dot');
        }
        if(item.logi){
          marker.textContent='';
          const airport=item.glyph==='✈';
          marker.classList.add('atlas-symbol',item.hotel?'atlas-hotel':airport?'atlas-airport':'atlas-station');
          const icon=document.createElementNS('http://www.w3.org/2000/svg','svg');
          icon.setAttribute('viewBox','0 0 24 24');
          const path=document.createElementNS(icon.namespaceURI,'path');
          path.setAttribute('d',item.hotel?'M3 19V5m0 9h18v5M6 14V9h5v5m0-4h8a2 2 0 0 1 2 2v2':
            airport?'M10.5 9V4a1.5 1.5 0 0 1 3 0v5l8 5v2l-8-2.5V18l2.5 2v1.5L12 20l-4 1.5V20l2.5-2v-4.5l-8 2.5v-2Z':
            'M5 5Q5 3 12 3T19 5V17H5ZM5 11H19M12 3V11M8 14V14.5M16 14V14.5M8 17L5 21M16 17L19 21');
          icon.append(path);marker.append(icon);
        }
        const node=L.marker(item.ll,{icon:L.divIcon({className:'atlas-anchor',html:marker,iconSize:[0,0]}),
          title:marker.title,interactive:allow,keyboard:allow&&data.mode!=='hotels',riseOnHover:true,riseOffset:3000,
          zIndexOffset:marker.classList.contains('atlas-dot')?-1000:0});
        if(allow&&data.mode!=='hotels'){
          const name=document.createElement('strong');name.textContent=item.name||'Место';
          node.bindPopup(name,{offset:[0,-9],closeButton:true});
          if(data.mode==='route'&&!data.dayLabels&&!item.logi&&item.n){
            node.on('click',()=>document.dispatchEvent(new CustomEvent('remanso:focus-stop',{detail:item.n})));
          }
        }
        node.addTo(overlays);
        if(data.mode==='route'&&!data.dayLabels){
          let label;
          if(!item.logi&&item.name){
            label=document.createElement('span');
            label.className='atlas-name';
            label.textContent=item.name;
            label.setAttribute('aria-hidden','true');
            node.getElement().append(label);
          }
          stops.push({node,label});
        }
        if(data.mode==='hotels')prices.push({node,marker,width:marker.offsetWidth});
      }
      arrangeNames();arrangePrices();interact();helpers.ready(rec);checkCoverage();
    }
    function resize(){
      const {clientWidth:w,clientHeight:h}=rec.canvas;
      m.invalidateSize({animate:false});
      if(w&&h&&fittedSize!==w+'x'+h&&((rec.data.preview&&!rec.fullscreen)||fittedSize==='0x0'))fit();
      arrangeNames();arrangePrices();interact();
    }
    return {update,fit,resize,
      redraw(){base.redraw();update()},remove(){stopped=true;window.removeEventListener('online',retry);m.remove();rec.expandButton=null}};
  }
  window.RemansoAtlas={create};
})();
