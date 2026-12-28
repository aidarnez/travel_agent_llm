/* Shared MapLibre map for trip and daily itinerary views. No build step. */
(() => {
  'use strict';
  const VENDOR = '/vendor/maplibre-gl-5.6.2/';
  const STYLES = {
    light: 'https://tiles.openfreemap.org/styles/positron',
    dark: 'https://tiles.openfreemap.org/styles/dark'
  };
  // Remanso's blue identity, with a graphite counterpart for dark mode.
  // Recolor the existing vector style, not the tiles or their geographic data.
  const PALETTES = {
    light: {
      land:'#F3F5F7', residential:'#EDF0F4', water:'#B6D7FA', park:'#D6E5D1',
      wood:'#C7DDC9', ice:'#F9F8F4', building:'#E3E7ED', buildingOutline:'#D6CBB9',
      path:'#E0D3BB', minorRoad:'#FFFFFF', road:'#FFFFFF', casing:'#D7DFE8',
      motorway:'#F7E4BF', roadSubtle:'#D8CDBB', runway:'#FFFFFF',
      rail:'#B9BEB5', boundary:'#97A8A1',
      placeText:'#173F45', roadText:'#526461', waterText:'#2C6B70',
      textHalo:'#FAF7EF', waterHalo:'#C3DEFA', route:'#075DD8'
    },
    dark: {
      land:'#202729', residential:'#272F31', water:'#173B42', park:'#29443B',
      wood:'#31493F', ice:'#3F5255', building:'#2B3436', buildingOutline:'#3D484A',
      path:'#4C514A', minorRoad:'#424B4D', road:'#3A4547', casing:'#526063',
      motorway:'#4E5550', roadSubtle:'#444E50', runway:'#394345',
      rail:'#566060', boundary:'#5B7775',
      placeText:'#E1E5D9', roadText:'#BAC8C6', waterText:'#91C9CD',
      textHalo:'#202729', waterHalo:'#173B42', route:'#85B7FF'
    }
  };
  const PIN_TYPES = new Set(['sight','food','walk','move']);
  const selector = '[data-remanso-map]';
  const records = new Map(), parked = new WeakMap(), fullscreenSlots = new WeakMap();
  const themeQuery = matchMedia('(prefers-color-scheme: dark)');
  let libraryPromise, cssPromise;

  // OpenFreeMap normally combines Latin and non-Latin names or prefers
  // name_en. Use one Russian label; never fall back to an English label.
  const cyrillic = 'абвгдеёжзийклмнопрстуфхцчшщъыьэюя';
  const asciiLetters = 'abcdefghijklmnopqrstuvwxyz';
  const containsLetter = (variable, letters) => ['any', ...Array.from(letters,
    letter => ['>=', ['index-of', letter, ['var', variable]], 0])];
  const russianLabel = () => ['let',
    'ru', ['to-string', ['coalesce', ['get','name:ru'], '']],
    'ruLegacy', ['to-string', ['coalesce', ['get','name_ru'], '']],
    'local', ['to-string', ['coalesce', ['get','name'], '']],
    ['let', 'localLower', ['downcase', ['var','local']],
      ['case',
        ['!=', ['var','ru'], ''], ['var','ru'],
        ['!=', ['var','ruLegacy'], ''], ['var','ruLegacy'],
        ['all', containsLetter('localLower', cyrillic), ['!', containsLetter('localLower', asciiLetters)]],
        ['var','local'], ''
      ]
    ]
  ];

  function usesName(field) {
    if (typeof field === 'string') return /\{name(?:[:_][\w-]+)?\}/.test(field);
    if (Array.isArray(field)) {
      return ((field[0] === 'get' || field[0] === 'has') &&
        typeof field[1] === 'string' && /^name(?:[:_][\w-]+)?$/.test(field[1])) ||
        field.some(usesName);
    }
    return field && typeof field === 'object' && Object.values(field).some(usesName);
  }

  // Keep the city outline legible at the itinerary's usual zoom (<=15).
  // Street-level detail returns gradually when the traveller zooms in.
  function detailZoom(layer) {
    const id = layer.id, source = layer['source-layer'];
    if (source === 'building' || /^(highway[-_]name[-_]path|road_oneway)/.test(id)) return 17;
    if (id === 'highway_minor' || id === 'highway_path' || /^(railway|road_.*pier)/.test(id)) return 16;
    if (source === 'aeroway' || source === 'housenumber' || source === 'poi') return 16;
    if (source === 'transportation_name') {
      if (/minor|other|shield/.test(id)) return 16;
      if (/major|motorway/.test(id)) return 14;
    }
    if (source === 'aerodrome_label' || id === 'waterway_line_label') return 14;
    if (/^(label_other|place_other|place_suburb|label_village|place_village)$/.test(id)) return 12;
    return 0;
  }

  function remansoStyle(style, name) {
    const p = PALETTES[name];
    // Match OpenFreeMap's semantic source layers and known road layer ids.
    // Keep all sources, attribution, filters and geometry; defer minor details.
    return {...style, layers:style.layers.map(layer => {
      const id = layer.id, source = layer['source-layer'];
      const paint = {...layer.paint};
      let layout = layer.layout;
      if (layer.type === 'background') paint['background-color'] = p.land;
      else if (layer.type === 'fill') {
        if (source === 'water') paint['fill-color'] = p.water;
        else if (source === 'park' || id === 'landuse_park') paint['fill-color'] = p.park;
        else if (source === 'landcover' && id.includes('wood')) {
          paint['fill-color'] = p.wood;
          delete paint['fill-pattern']; // Let the new forest color show through.
        } else if (source === 'landcover' && /ice|glacier/.test(id)) paint['fill-color'] = p.ice;
        else if (id === 'landuse_residential') paint['fill-color'] = p.residential;
        else if (source === 'building') {
          paint['fill-color'] = p.building;
          paint['fill-outline-color'] = p.building;
        } else if (source === 'aeroway') paint['fill-color'] = p.runway;
        else if (source === 'transportation' && id.includes('pier')) paint['fill-color'] = p.land;
      } else if (layer.type === 'line') {
        if (source === 'waterway' || source === 'water') paint['line-color'] = p.water;
        else if (source === 'boundary') paint['line-color'] = p.boundary;
        else if (source === 'aeroway') paint['line-color'] = id.includes('casing') ? p.casing : p.runway;
        else if (source === 'transportation') {
          if (id.includes('pier')) paint['line-color'] = p.land;
          else if (id.startsWith('railway')) paint['line-color'] = id.includes('dashline') ? p.land : p.rail;
          else if (/^(highway|tunnel_motorway)/.test(id)) {
            paint['line-color'] = id.includes('casing') ? p.casing :
              id.includes('subtle') ? p.roadSubtle :
              id.includes('motorway') ? p.motorway :
              id.includes('path') ? p.path :
              id.includes('minor') ? p.minorRoad : p.road;
          }
        }
      } else if (layer.type === 'symbol' && usesName(layout?.['text-field'])) {
        // Translate before the initial render, without touching shields, numbers or icons.
        layout = {...layout, 'text-field':russianLabel(), 'text-transform':'none'};
        const water = source === 'water_name' || source === 'waterway';
        paint['text-color'] = water ? p.waterText : source === 'place' ? p.placeText : p.roadText;
        paint['text-halo-color'] = water ? p.waterHalo : p.textHalo;
        paint['text-halo-width'] = paint['text-halo-width'] ?? 0.8;
      }
      const threshold = detailZoom(layer);
      const minzoom = Math.max(layer.minzoom ?? 0, threshold);
      // A provider layer whose zoom range ends earlier must not be given an
      // invalid range. Hide it rather than introducing a style validation error.
      const defer = threshold > (layer.minzoom ?? 0);
      const hidden = defer && minzoom >= (layer.maxzoom ?? 24);
      if (hidden) layout = {...layout, visibility:'none'};
      const paintChanged = Object.keys(paint).length !== Object.keys(layer.paint || {}).length ||
        Object.entries(paint).some(([key, value]) => value !== layer.paint?.[key]);
      return layout !== layer.layout || paintChanged || defer
        ? {...layer, ...(layout ? {layout} : {}), ...(defer && !hidden ? {minzoom} : {}), paint}
        : layer;
    })};
  }

  function setMapStyle(map, name) {
    map.setStyle(STYLES[name], {diff:false, transformStyle:(_previous, style) => remansoStyle(style, name)});
  }

  function theme() {
    const explicit = document.documentElement.getAttribute('data-theme');
    return explicit === 'dark' || (explicit !== 'light' && themeQuery.matches) ? 'dark' : 'light';
  }

  function asset(tag, url) {
    return new Promise((resolve,reject) => {
      const element = document.createElement(tag);
      const finish = (error) => {
        clearTimeout(timer);
        element.onload = element.onerror = null;
        if(error) { element.remove(); reject(error); } else resolve(element);
      };
      const timer = setTimeout(() => finish(new Error('MapLibre asset timeout')), 15000);
      element.onload = () => finish();
      element.onerror = () => finish(new Error('MapLibre asset unavailable'));
      if(tag === 'link') { element.rel = 'stylesheet'; element.href = url; }
      else { element.src = url; element.async = true; }
      document.head.append(element);
    });
  }

  function loadLibrary() {
    if (!libraryPromise) {
      libraryPromise = Promise.all([
        cssPromise ||= asset('link', VENDOR + 'maplibre-gl.css').catch(error => { cssPromise = null; throw error; }),
        window.maplibregl ? Promise.resolve() : asset('script', VENDOR + 'maplibre-gl.js')
      ]).then(() => {
        if (!window.maplibregl) throw new Error('MapLibre did not initialize');
        return window.maplibregl;
      }).catch(error => { libraryPromise = null; throw error; });
    }
    return libraryPromise;
  }

  // App coordinates are [lat, lon]; MapLibre and GeoJSON require [lon, lat].
  function validLL(ll) {
    return Array.isArray(ll) && ll.length === 2 &&
      ll.every(Number.isFinite) && Math.abs(ll[0]) <= 85.051129 &&
      Math.abs(ll[1]) <= 180 && !(ll[0] === 0 && ll[1] === 0);
  }
  const lngLat = ll => [ll[1], ll[0]];
  const points = data => data.groups.flatMap(group => group.items.filter(item => validLL(item.ll)));
  function lines(data) {
    const features = [];
    if(data.mode === 'places' || data.mode === 'hotels') return {type:'FeatureCollection',features};
    for (const group of data.groups) {
      let coordinates = [];
      const flush = () => {
        if (coordinates.length > 1) features.push({
          type: 'Feature', properties: {}, geometry: {type: 'LineString', coordinates}
        });
        coordinates = [];
      };
      for (const item of group.items) {
        if (validLL(item.ll)) coordinates.push(lngLat(item.ll));
        else flush(); // Do not fabricate a segment across an unknown location.
      }
      flush();
    }
    return {type:'FeatureCollection', features};
  }

  function retry(rec) {
    if (!rec.disposed) { clearMap(rec); start(rec); }
  }
  function status(rec, kind, message) {
    const node = rec.status;
    node.hidden = !message;
    node.className = 'rm-map-status' + (kind === 'error' ? ' rm-map-error' : '');
    node.replaceChildren();
    if (!message) return;
    const text = document.createElement('span');
    text.textContent = message;
    node.append(text);
    if (kind === 'error') {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = 'Повторить';
      button.className = 'rm-map-retry';
      button.addEventListener('click', event => {
        event.stopPropagation();
        retry(rec);
      });
      node.append(button);
    }
  }
  function syncFullscreenButton(button, active) {
    button.className = active ? 'maplibregl-ctrl-shrink' : 'maplibregl-ctrl-fullscreen';
    button.title = active ? 'Закрыть увеличенную карту' : 'Открыть увеличенную карту';
    button.setAttribute('aria-label', button.title);
    button.setAttribute('aria-pressed', String(active));
    button.setAttribute('aria-expanded', String(active));
    button.setAttribute('aria-haspopup', 'dialog');
  }

  function previewInteraction(rec, expanded) {
    if (!rec.data.preview || !rec.map || rec.atlas) return;
    const map = rec.map;
    for (const handler of ['scrollZoom','dragPan','boxZoom','keyboard','doubleClickZoom','touchZoomRotate']) {
      if (expanded) map[handler]?.enable();
      else map[handler]?.disable();
    }
    if (map.getCanvas) map.getCanvas().tabIndex = expanded ? 0 : -1;
  }

  function closeFullscreen(rec, restore = true) {
    const fs = rec.fullscreen;
    if (!fs) return;
    rec.fullscreen = null;
    fullscreenSlots.delete(fs.slot);
    document.removeEventListener('keydown', fs.onKey, true);
    if (restore && fs.slot.isConnected) fs.slot.replaceWith(rec.host);
    fs.overlay.remove();
    for (const [node, inert] of fs.blocked) node.inert = inert;
    syncFullscreenButton(fs.button, false);
    if (restore && rec.host.isConnected) {
      previewInteraction(rec, false);
      rec.map?.resize();
      if (rec.data.preview && (rec.atlas || rec.map?.isStyleLoaded())) fit(rec);
      fs.button.focus({preventScroll:true});
    }
  }

  function openFullscreen(rec, button) {
    if (rec.fullscreen || !rec.host.isConnected || !rec.map) return;
    // Use a plain HTML overlay: showModal() is unavailable or can throw in
    // some webviews. Its failure must never strand a map outside the page.
    const overlay = document.createElement('div');
    overlay.className = 'rm-map-overlay';
    const dialog = document.createElement('div');
    dialog.className = 'rm-map-fullscreen';
    dialog.setAttribute('role', 'dialog');
    dialog.setAttribute('aria-modal', 'true');
    dialog.setAttribute('aria-label', 'Увеличенная карта');
    dialog.tabIndex = -1;
    const slot = document.createElement('div');
    slot.className = rec.host.className;
    slot.style.cssText = rec.host.style.cssText;
    slot.dataset.remansoMap = rec.host.dataset.remansoMap;
    slot.dataset.mapConfig = rec.host.dataset.mapConfig;
    slot.setAttribute('aria-hidden','true');
    slot.style.visibility = 'hidden';
    const fs = rec.fullscreen = {dialog, overlay, slot, button, blocked:[]};
    fs.onKey = event => {
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopImmediatePropagation();
        closeFullscreen(rec);
      } else if (event.key === 'Tab') {
        const focusable = Array.from(dialog.querySelectorAll('button:not([disabled]),a[href],[tabindex]:not([tabindex="-1"])'))
          .filter(el => el.getClientRects().length);
        const first = focusable[0], last = focusable[focusable.length-1];
        if (!first) { event.preventDefault(); dialog.focus(); return; }
        const active = document.activeElement;
        if (!dialog.contains(active) || (event.shiftKey ? active === first : active === last)) {
          event.preventDefault();
          (event.shiftKey ? last : first).focus();
        }
      }
    };
    let backdropDown = false;
    overlay.addEventListener('pointerdown', event => { backdropDown = event.target === overlay; });
    overlay.addEventListener('click', event => {
      event.stopPropagation();
      if (backdropDown && event.target === overlay) closeFullscreen(rec);
      backdropDown = false;
    });
    try {
      rec.host.replaceWith(slot);
      fullscreenSlots.set(slot, rec);
      overlay.append(dialog);
      document.body.append(overlay);
      dialog.append(rec.host);
      // Keep the underlying page visible but prevent accidental interaction.
      for (const node of document.body.children) {
        if (node === overlay || /^(SCRIPT|STYLE|LINK)$/.test(node.tagName)) continue;
        fs.blocked.push([node, !!node.inert]);
        node.inert = true;
      }
      document.addEventListener('keydown', fs.onKey, true);
      syncFullscreenButton(button, true);
      previewInteraction(rec, true);
      rec.map.resize();
      if (rec.data.preview && (rec.atlas || rec.map.isStyleLoaded())) fit(rec);
      button.focus({preventScroll:true});
    } catch (error) {
      closeFullscreen(rec);
      console.warn('Remanso map dialog:', error);
    }
  }

  function fullscreenControl(rec) {
    let container;
    return {
      onAdd() {
        container = document.createElement('div');
        container.className = 'maplibregl-ctrl maplibregl-ctrl-group rm-map-expand-control';
        const button = document.createElement('button');
        button.type = 'button';
        syncFullscreenButton(button, false);
        const icon = document.createElement('span');
        icon.className = 'maplibregl-ctrl-icon';
        icon.setAttribute('aria-hidden', 'true');
        button.append(icon);
        if (rec.data.preview) {
          const label = document.createElement('span');
          label.className = 'rm-map-expand-label';
          label.textContent = 'Открыть карту';
          button.append(label);
        }
        rec.expandButton = button;
        button.addEventListener('click', event => {
          event.preventDefault();
          event.stopPropagation();
          rec.fullscreen ? closeFullscreen(rec) : openFullscreen(rec, button);
        });
        container.append(button);
        return container;
      },
      onRemove() {
        closeFullscreen(rec, !rec.disposed);
        rec.expandButton = null;
        container?.remove();
      }
    };
  }

  function clearMap(rec) {
    closeFullscreen(rec, !rec.disposed);
    rec.generation++;
    clearTimeout(rec.timer);
    rec.markers.forEach(marker => marker.remove());
    rec.markers = [];
    rec.prices = [];
    if (rec.map) { rec.map.remove(); rec.map = null; }
    rec.atlas=null;
    rec.canvas.replaceChildren();
    rec.applied = '';
  }
  function dispose(rec) {
    rec.disposed = true;
    if (rec.observer) rec.observer.disconnect();
    clearMap(rec);
    records.delete(rec.host);
  }

  function fit(rec) {
    if(rec.atlas)return rec.atlas.fit();
    const map = rec.map;
    const locations = points(rec.data).map(item => lngLat(item.ll));
    if (!locations.length) {
      map.jumpTo({center: validLL(rec.data.center) ? lngLat(rec.data.center) : [0,0],
        zoom: validLL(rec.data.center) ? 11 : 1.5});
      return;
    }
    if (locations.length === 1 || locations.every(p => p[0] === locations[0][0] && p[1] === locations[0][1])) {
      map.jumpTo({center: locations[0], zoom: 15});
      return;
    }
    const bounds = new window.maplibregl.LngLatBounds(locations[0], locations[0]);
    for (const location of locations) bounds.extend(location);
    const snippet = rec.data.preview && !rec.fullscreen;
    const padding = snippet ? Math.max(12, Math.min(24, Math.floor(rec.canvas.clientHeight / 8))) : Math.max(12, Math.min(42, Math.floor(rec.canvas.clientHeight / 5)));
    // The compact attribution can wrap onto two lines. Keep the lowest pin
    // above it on the 300px map without covering or hiding the attribution.
    const bottom = snippet ? Math.max(28, Math.min(54, Math.floor(rec.canvas.clientHeight * 0.3))) : Math.max(padding, Math.min(60, Math.floor(rec.canvas.clientHeight * 0.35)));
    map.fitBounds(bounds, {padding:{top:padding,right:padding,bottom,left:padding}, maxZoom: 15, duration: 0});
  }

  function updateOverlays(rec) {
    if(rec.atlas)return rec.atlas.update();
    const map = rec.map;
    const data = rec.data;
    if (!map || !map.isStyleLoaded()) return;
    const source = map.getSource('remanso-route');
    if (source) source.setData(lines(data));
    else if(data.mode !== 'places' && data.mode !== 'hotels') {
      map.addSource('remanso-route', {type:'geojson', data:lines(data)});
      map.addLayer({id:'remanso-route-line', type:'line', source:'remanso-route',
        layout:{'line-cap':'round','line-join':'round'},
        paint:{'line-color':PALETTES[rec.style].route,
          'line-width':2.5, 'line-dasharray':[2,2], 'line-opacity':0.9}});
    }
    rec.markers.forEach(marker => marker.remove());
    rec.markers = [];
    rec.prices = [];
    for (const group of data.groups) {
      for (const item of group.items) {
        if (!validLL(item.ll)) continue;
        const hotels = data.mode === 'hotels';
        const marker = makePin(data,group,item);
        const pin = new window.maplibregl.Marker({element:marker, anchor:'center'}).setLngLat(lngLat(item.ll));
        if (data.mode==='route' && !data.dayLabels && !item.logi && item.n)
          marker.addEventListener('click',()=>document.dispatchEvent(new CustomEvent('remanso:focus-stop',{detail:item.n})));
        if (data.interactive && !hotels) pin.setPopup(new window.maplibregl.Popup({offset:15, closeButton:true}).setText(item.name || 'Место'));
        pin.addTo(map);
        rec.markers.push(pin);
        if (hotels) rec.prices.push({node:pin, marker, width:marker.offsetWidth});
      }
    }
    if (rec.applied !== rec.signature) {
      fit(rec);
      rec.applied = rec.signature;
    }
    arrangeMapPrices(rec);
    ready(rec);
  }
  // Keep the highest ranked price visible where hotel labels overlap.
  function arrangeHotelPrices(prices, project) {
    const taken = [];
    for (const {node,marker,width} of prices) {
      const {x,y} = project(node);
      const compact = taken.some(p => Math.abs(p.y-y)<33 && Math.abs(p.x-x)<(p.width+width)/2+6);
      marker.classList.toggle('atlas-compact', compact);
      node.setZIndexOffset?.(compact ? 0 : 1000);
      if (!compact) taken.push({x,y,width});
    }
  }
  function arrangeMapPrices(rec) {
    if (rec.prices?.length) arrangeHotelPrices(rec.prices, pin=>rec.map.project(pin.getLngLat()));
  }
  function makePin(data,group,item) {
    const hotels = data.mode === 'hotels';
    const marker = document.createElement(hotels?'button':'span');
        const type = item.logi ? (item.hotel ? 'food' : 'move') : (PIN_TYPES.has(item.type) ? item.type : 'sight');
        const places = data.mode === 'places';
        marker.className = 'rm-map-pin rm-map-pin-' + type + (places ? ' rm-map-idea-pin' : item.logi ? ' rm-map-logi' : '');
        marker.textContent = places ? '' : String(item.logi ? (item.glyph || '•') : (data.dayLabels ? group.label : item.n ?? '•'));
        marker.title = String(item.name || '');
        if(hotels) {
          marker.type = 'button';
          marker.className = 'rm-map-pin rm-map-hotel-pin' + (item.featured?' featured':'') + (item.saved?' saved':'');
          marker.textContent = item.price && item.price !== 'Цена не указана' ? item.price : String(item.n);
          marker.title = [item.name,item.price].filter(Boolean).join(' · ');
          marker.setAttribute('aria-label',marker.title + ', подробнее');
          marker.dataset.bookingDetail = 'hotel';
          marker.dataset.bookingId = item.hotelId;
          marker.dataset.bookingSaved = item.saved?'1':'0';
        }
    return marker;
  }
  function ready(rec) {
    const data=rec.data;
    clearTimeout(rec.timer);
    status(rec, 'ready', '');
    const known = points(data).length;
    const missing = data.groups.reduce((total, group) => total + group.items.length, 0) - known;
    rec.hint.textContent = data.pickPoint ? '' : missing && data.resolving ? (data.webSearching ? 'Ищем координаты в интернете…' : 'Уточняем координаты мест…') : !known ? 'Пока нет мест с точными координатами.' : missing ? 'Без координат: ' + missing : '';
    rec.hint.hidden = !rec.hint.textContent;
  }


  function useAtlas(rec) {
    clearMap(rec);
    if(window.RemansoAtlas && window.L) {
      try {
        rec.style=theme();
        rec.atlas=rec.map=window.RemansoAtlas.create(rec,{points,lines,validLL,pin:makePin,ready,fullscreenControl,arrangeHotelPrices,retry});
        rec.atlas.update();
        return;
      } catch(err) { console.warn('Remanso atlas:',err);clearMap(rec); }
    }
    status(rec,'error','Не удалось загрузить карту. Проверьте интернет-соединение.');
  }

  function armTimeout(rec) {
    clearTimeout(rec.timer);
    rec.timer = setTimeout(() => {
      if (!rec.disposed) {
        useAtlas(rec);
      }
    }, 7000);
  }

  async function start(rec) {
    const generation = ++rec.generation;
    status(rec,'loading','Загрузка карты…');
    try {
      const lib = await loadLibrary();
      if (rec.disposed || generation !== rec.generation) return;
      rec.style = theme();
      const initial = points(rec.data)[0]?.ll || rec.data.center;
      const map = new lib.Map({
        container:rec.canvas,
        center:validLL(initial) ? lngLat(initial) : [0,0],
        zoom:validLL(initial) ? 11 : 1.5,
        interactive:rec.data.interactive, dragRotate:false, pitchWithRotate:false,
        touchPitch:false, scrollZoom:rec.data.interactive && !rec.data.preview, attributionControl:{compact:true},
        maxPitch:0, renderWorldCopies:false,
        locale:{'NavigationControl.ZoomIn':'Приблизить',
          'NavigationControl.ZoomOut':'Отдалить',
          'NavigationControl.ResetBearing':'Сбросить поворот',
          'AttributionControl.ToggleAttribution':'Сведения об источниках'}
      });
      rec.map = map;
      rec.tileErrors=0;
      map.on('zoomend', () => { if(rec.map===map) arrangeMapPrices(rec); });
      map.on('click', e => {
        if (rec.data.pickPoint) document.dispatchEvent(new CustomEvent('remanso:pick-point', {detail:{lat:e.lngLat.lat,lon:e.lngLat.lng}}));
      });
      if (rec.data.interactive) {
        map.addControl(fullscreenControl(rec), 'top-right');
        map.addControl(new lib.NavigationControl({showCompass:false}), 'top-right');
        previewInteraction(rec, false);
      }
      map.on('style.load', () => {
        if (rec.map !== map) return;
        try { updateOverlays(rec); } catch (e) { console.warn('Remanso map overlays:', e); }
      });
      map.once('load', () => {
        if (rec.map !== map) return;
        clearTimeout(rec.timer);
        updateOverlays(rec);
      });
      map.on('idle', () => {
        if (rec.map !== map) return;
        if (rec.applied !== rec.signature) updateOverlays(rec);
      });
      map.on('error', e => {
        if (rec.map !== map) return;
        if (!rec.applied || (e.tile && ++rec.tileErrors >= 4)) return useAtlas(rec);
        console.warn('Remanso map:', e.error?.message || 'Map resource unavailable');
      });
      armTimeout(rec);
      setMapStyle(map, rec.style);
    } catch (error) {
      if (rec.disposed || generation !== rec.generation) return;
      useAtlas(rec);
      console.warn('Remanso map initialization:', error);
    }
  }

  function makeRecord(host, data, signature) {
    const rec = {
      host, data, signature, map:null, markers:[], generation:0,
      canvas:host.querySelector('.rm-map-canvas'), status:host.querySelector('.rm-map-status'),
      hint:host.querySelector('.rm-map-hint'), disposed:false, applied:''
    };
    records.set(host, rec);
    // A compact map is a preview; preserve the existing action when tapping it.
    host.addEventListener('click', event => {
      if (event.target.closest('button,a,.maplibregl-control-container')) return;
      if (rec.data.preview && !rec.fullscreen) {
        // A numbered stop already selects the visible detail card next to the timeline.
        // Expanding on the same click would make the card's actions inert.
        if (rec.data.mode === 'route' && !rec.data.dayLabels &&
            event.target.closest('.rm-map-pin:not(.rm-map-logi),.atlas-name') &&
            host.closest('.route-detail-preview')?.querySelector('.jr-focus')?.offsetWidth) return;
        if (rec.expandButton) {
          event.preventDefault();
          event.stopPropagation();
          openFullscreen(rec, rec.expandButton);
        }
        return;
      }
      if (rec.data.interactive) return;
      host.closest('.mapbox')?.querySelector('button[data-tmap],button[data-act="toggleMap"]')?.click();
    });
    if (typeof ResizeObserver === 'function') {
      rec.observer = new ResizeObserver(() => {
        if (rec.map && rec.host.isConnected && rec.canvas.clientHeight) rec.map.resize();
      });
      rec.observer.observe(rec.canvas);
    }
    start(rec);
    return rec;
  }

  // render() replaces the surrounding HTML. Keep WebGL canvases alive across rerenders.
  function beforeRender(root) {
    const stash = new Map();
    for (const host of root.querySelectorAll(selector)) {
      const rec = records.get(host) || fullscreenSlots.get(host);
      if (rec) {
        stash.set(host.dataset.remansoMap, rec);
        host.remove();
      }
    }
    parked.set(root, stash);
  }
  function mount(root) {
    const stash = parked.get(root) || new Map();
    parked.delete(root);
    for (const host of root.querySelectorAll(selector)) {
      if (records.has(host) || fullscreenSlots.has(host)) continue;
      const signature = host.dataset.mapConfig;
      let data;
      try { data = JSON.parse(signature); } catch (_) { continue; }
      const key = host.dataset.remansoMap;
      const old = stash.get(key);
      if (old) stash.delete(key);
      if (old && old.data.interactive === data.interactive && !!old.data.preview === !!data.preview) {
        const target = old.fullscreen?.slot || old.host;
        host.replaceWith(target);
        if (old.fullscreen) {
          target.className = host.className;
          target.style.cssText = host.style.cssText;
          target.style.visibility = 'hidden';
          target.dataset.mapConfig = signature;
        }
        old.host.className = host.className;
        old.host.style.cssText = host.style.cssText;
        old.host.dataset.mapConfig = signature;
        const changed = old.signature !== signature;
        old.data = data;
        old.signature = signature;
        if (old.map) {
          old.map.resize();
          if (changed) updateOverlays(old);
        }
      } else {
        if (old) dispose(old);
        makeRecord(host, data, signature);
      }
    }
    for (const rec of stash.values()) dispose(rec);
    for (const rec of records.values()) {
      if (!rec.host.isConnected) dispose(rec);
    }
  }

  function syncTheme() {
    const next = theme();
    for (const rec of records.values()) {
      if (!rec.map || rec.style === next) continue;
      rec.style = next;
      if(rec.atlas){rec.atlas.redraw(); continue;}
      status(rec, 'loading', 'Загрузка карты…');
      setMapStyle(rec.map, next);
      // A style change preserves the viewport; overlays are restored on style.load.
      armTimeout(rec);
      const map = rec.map;
      map.once('idle', () => {
        if (rec.map === map && map.isStyleLoaded()) {
          clearTimeout(rec.timer);
          updateOverlays(rec);
        }
      });
    }
  }
  themeQuery.addEventListener?.('change', syncTheme);
  new MutationObserver(syncTheme).observe(document.documentElement,{attributes:true,attributeFilter:['data-theme']});
  window.RemansoMaps = {beforeRender, mount, validLL, closeHotelMap(){for(const rec of records.values())if(rec.data.mode==='hotels'&&rec.fullscreen)closeFullscreen(rec);}};
})();
