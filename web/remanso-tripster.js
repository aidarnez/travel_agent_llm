/* Tripster search for Ideas. */
(function (root) {
  'use strict';
  const types = {private:'Индивидуальная', group:'Групповая', tour:'Тур', ticket:'Билет'};
  const errors = {
    city_unavailable:'Tripster не нашёл этот город в каталоге.',
    empty:'По заданным условиям ничего не нашлось.',
    error:'Tripster временно недоступен.'
  };
  const date = value => value.split('-').reverse().join('.');
  const dates = (first, last) => last && last !== first ? date(first)+' — '+date(last) : date(first);
  const number = new Intl.NumberFormat('ru', {maximumFractionDigits:2});

  function create({request, draw, on, esc}) {
    const records = new Map();
    const widgetMarkup = new WeakMap();
    let widgetOnly = false;
    const card = item => {
      const hours = Number(item.duration_hours);
      const facts = [
        types[item.type],
        hours > 0 && item.type !== 'tour' && number.format(hours)+' ч',
        Number(item.rating) > 0 && Number(item.review_count) > 0 && '★ '+number.format(item.rating)+' ('+item.review_count+')'
      ].filter(Boolean).join(' · ');
      return `<article class="panel tripster-card">
        ${/^https:\/\//.test(item.photo||'')?`<img src="${esc(item.photo)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.hidden=true">`:''}
        <h4>${esc(item.title)}</h4>
        ${facts?`<small class="sub">${esc(facts)}</small>`:''}
        ${item.description?`<p>${esc(item.description)}</p>`:''}
        <div class="tripster-actions">${item.price_label?`<b>${esc(item.price_label)}</b>`:''}
          ${/^https:\/\/experience\.tripster\.ru\//.test(item.url||'')?`<a class="btn sm ghost" href="${esc(item.url)}" target="_blank" rel="noopener noreferrer" data-ext>На Tripster</a>`:''}
        </div>
      </article>`;
    };

    function markup(scope, options, presentation = 'collapsible') {
      const signature = JSON.stringify([options,presentation]);
      let record = records.get(scope);
      if (record?.signature !== signature) {
        record = {signature, options, widgetSize:presentation==='expanded'?12:3,
                  open:false, index:0, query:'', category:'all', useDates:true, items:[], status:'', page:1};
        records.set(scope, record);
        if (records.size > 48) records.delete(records.keys().next().value);
      }
      const selected = options[record.index];
      if (!selected) return '';
      const id = 'tripster-'+scope;
      const preview = presentation === 'preview';
      const expanded = presentation !== 'collapsible';
      const open = expanded || record.open;
      if (preview && !record.status) showWidget(record, fields(record));
      if (expanded && !preview && !record.status && !record.loading && !record.queued) {
        record.queued = true;
        queueMicrotask(() => {
          record.queued = false;
          if (records.get(scope) === record && document.getElementById(id)) load(scope,record,1,fields(record));
        });
      }
      const widget = record.status === 'widget';
      const retry = record.status === 'error' && !record.loading
        ? `<button type="button" class="btn sm ghost" data-ts-action="retry">Повторить</button>` : '';
      const feedback = record.loading ? 'Ищем на Tripster…' : errors[record.status];
      const editable = !record.loading;
      return `<section class="panel tripster${preview?' tripster-preview':''}" data-ts-panel="${esc(scope)}">
        ${expanded?`<h3 class="h tripster-heading" id="${esc(id)}">${preview?'Экскурсии':'Экскурсии и развлечения'}</h3>`:
        `<button type="button" class="btn ghost tripster-toggle" id="${esc(id)}" data-ts-action="toggle"
          aria-expanded="${open}" aria-controls="${esc(id)}-results">Экскурсии и развлечения</button>`}
        <div id="${esc(id)}-results"${open?'':' hidden'} class="tripster-results">
        ${!open?'':`
          ${expanded?'':`<form data-ts-form class="tripster-form${widget?' tripster-widget-form':''}">
            ${!widget&&options.length>1?`<label class="field">Остановка<select name="stop" ${editable?'':'disabled'}>
              ${options.map((option,i)=>`<option value="${i}" ${i===record.index?'selected':''}>${esc(option.label||option.city)}</option>`).join('')}
            </select></label>`:''}
            <label class="field">Что ищете<input id="${esc(id)}-query" name="query" type="search" value="${esc(record.query)}" placeholder="Например, прогулка на корабле" maxlength="100" ${editable?'':'disabled'}></label>
            ${widget?'':`<label class="field">Формат<select name="category" ${editable?'':'disabled'}>
              ${[['all','Все варианты'],['tours','Экскурсии и туры'],['tickets','Входные билеты']].map(([key,label])=>`<option value="${key}" ${key===record.category?'selected':''}>${label}</option>`).join('')}
            </select></label>`}
            <button class="btn" ${editable?'':'disabled'}>Найти</button>
            ${!widget&&selected.start_date?`<label class="tripster-dates"><input name="useDates" type="checkbox" ${record.useDates?'checked':''} ${editable?'':'disabled'}> На даты поездки · ${dates(selected.start_date,selected.end_date)}</label>`:''}
          </form>`}
          ${widget?`
            <div id="${esc(id)}-widget" data-ts-widget="${esc(record.widgetSource)}"></div>
            ${record.widgetFailed?`<button type="button" class="btn sm ghost" data-ts-action="retry-widget">Повторить</button>`:''}
            ${preview?'':'<p class="sub">Даты и наличие мест можно проверить на Tripster.</p>'}
          `:''}
          ${record.advertiser?`<p class="sub">Реклама · ${esc(record.advertiser)}</p>`:''}
          ${record.items.length?`<div class="tripster-grid">${record.items.map(card).join('')}</div>`:''}
          <p class="sub tripster-feedback" role="status">${feedback||''}</p>
          ${retry}
          ${record.hasMore&&record.status!=='error'?`<button type="button" class="btn ghost" data-ts-action="more" ${record.loading?'disabled':''}>Показать ещё</button>`:''}
        `}
        </div>
      </section>`;
    }

    function showWidget(record, filters) {
      const {city,country} = record.options[filters.index];
      const params = new URLSearchParams({city:city||'',country:country||'',q:filters.query.trim(),num:record.widgetSize});
      if (record.widgetAttempt) params.set('retry',record.widgetAttempt);
      record.widgetSource = '/tripster-widget.html?v=list2#'+params;
      record.widgetFilters = filters;
      record.widgetFailed = false;
      record.items = [];
      record.hasMore = false;
      record.advertiser = '';
      record.status = 'widget';
    }

    async function load(scope, record, page, filters) {
      if (record.loading) return;
      const {city,country,start_date,end_date,travelers,children} = record.options[filters.index];
      if (widgetOnly || record.status === 'widget' || !city) {
        record.widgetAttempt = (record.widgetAttempt||0)+1;
        showWidget(record,filters);
        draw();
        return;
      }
      record.loading = true;
      record.retry = {page, filters};
      const params = new URLSearchParams({city,category:filters.category,page});
      if (country) params.set('country',country);
      if (travelers) params.set('travelers',travelers);
      if (children) params.set('children','true');
      if (filters.query.trim()) params.set('q',filters.query.trim());
      if (filters.useDates && start_date) {
        params.set('start_date',start_date);
        if (end_date) params.set('end_date',end_date);
      }
      if (page === 1) {
        record.items = [];
        record.hasMore = false;
        record.advertiser = '';
      }
      draw();
      try {
        const data = await request('/catalog/experiences?'+params,{timeout:15000});
        if (data.status === 'disabled') {
          widgetOnly = true;
          showWidget(record,filters);
          return;
        }
        const seen = new Set(record.items.map(item=>item.id));
        record.items.push(...data.items.filter(item=>!seen.has(item.id)));
        record.status = data.status === 'empty' && record.items.length ? 'ready' : data.status;
        record.hasMore = data.has_more;
        record.advertiser = data.advertiser || record.advertiser;
        if (data.status !== 'error') {
          record.filters = filters;
          record.page = page;
        }
      } catch (error) {
        if (error.status === 404) {
          widgetOnly = true;
          showWidget(record,filters);
        } else record.status = 'error';
      } finally {
        record.loading = false;
        if (records.get(scope) === record && document.getElementById('tripster-'+scope)) draw();
      }
    }

    function replaceWidgetContent(main, html, keep) {
      if (!html.includes('data-ts-widget=')) {
        widgetMarkup.delete(main);
        return false;
      }
      // Polling a city can redraw Ideas with identical markup. Leave its iframe mounted.
      if (widgetMarkup.get(main) === html && main.querySelector('iframe[data-ts-widget-frame]')) return true;
      const template = document.createElement('template');
      template.innerHTML = html;
      const slots = [...template.content.querySelectorAll('[data-ts-widget]')];
      if (!slots.length) return false;
      const frames = new Map([...main.querySelectorAll('iframe[data-ts-widget-frame]')].map(frame=>[frame.parentNode.id,frame]));
      const outgoing = [...main.childNodes].filter(node=>node!==keep);
      main.append(template.content);
      for (const slot of slots) {
        const source = slot.dataset.tsWidget, previous = frames.get(slot.id);
        if (previous?.getAttribute('src') === source && typeof slot.moveBefore === 'function') {
          slot.moveBefore(previous,null);
          continue;
        }
        const frame = document.createElement('iframe');
        frame.title = 'Подборка экскурсий Tripster';
        frame.className = 'tripster-widget-frame';
        frame.dataset.tsWidgetFrame = '';
        frame.setAttribute('sandbox','allow-scripts allow-popups allow-popups-to-escape-sandbox');
        frame.height = previous?.getAttribute('height') || '40';
        frame.src = source;
        slot.append(frame);
      }
      outgoing.forEach(node=>node.remove());
      widgetMarkup.set(main,html);
      return true;
    }

    const fields = record => ({index:record.index,query:record.query,category:record.category,useDates:record.useDates});
    const scopeOf = element => element.closest('[data-ts-panel]')?.dataset.tsPanel;
    on('message', event => {
      if (event.origin !== 'null' || !['remanso-tripster-height','remanso-tripster-unavailable'].includes(event.data?.type)) return;
      const frame = [...document.querySelectorAll('iframe[data-ts-widget-frame]')].find(frame=>frame.contentWindow===event.source);
      if (!frame) return;
      if (event.data.type === 'remanso-tripster-height') {
        if (Number.isInteger(event.data.height)) frame.height = String(Math.max(1,Math.min(6000,event.data.height)));
      } else {
        const record = records.get(scopeOf(frame));
        if (!record || record.widgetFailed) return;
        record.widgetFailed = true;
        draw();
      }
    },false,root);
    on('input', event => {
      const target = event.target;
      if (target.name !== 'query' || !target.closest('[data-ts-form]')) return;
      records.get(scopeOf(target)).query = target.value;
    });
    on('change', event => {
      const target = event.target;
      if (!target.closest('[data-ts-form]')) return;
      const scope = scopeOf(target), record = records.get(scope);
      if (target.name === 'category') record.category = target.value;
      if (target.name === 'useDates') record.useDates = target.checked;
      if (target.name === 'stop') {
        record.index = Number(target.value);
        load(scope, record, 1, fields(record));
      }
    });
    on('submit', event => {
      if (!event.target.matches('[data-ts-form]')) return;
      event.preventDefault();
      const scope = scopeOf(event.target), record = records.get(scope);
      load(scope, record, 1, fields(record));
    });
    on('click', event => {
      const button = event.target.closest('[data-ts-action]');
      if (!button) return;
      const scope = scopeOf(button), record = records.get(scope);
      const action = button.dataset.tsAction;
      if (action === 'toggle') {
        record.open = !record.open;
        if (record.open && !record.status && !record.loading) load(scope, record, 1, fields(record));
        else draw();
        document.getElementById('tripster-'+scope)?.focus({preventScroll:true});
      } else if (action === 'more') {
        load(scope, record, record.page+1, record.filters);
      } else if (action === 'retry') {
        load(scope, record, record.retry.page, record.retry.filters);
      } else if (action === 'retry-widget') {
        load(scope,record,1,record.widgetFilters);
      }
    });
    return {markup,replaceWidgetContent};
  }

  root.RemansoTripster = {create, dates};
})(globalThis);
