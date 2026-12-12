'use strict';
const $ = id => document.getElementById(id);
const demoMode = document.body?.dataset.mode === 'demo';
const confidenceLabels = {high:'высокая',medium:'средняя',low:'низкая',none:'отсутствует'};
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const verdicts = {unknown:'○ Недостаточно данных',risky:'△ Есть риски',partially_accessible:'△ Частично доступно',unlikely_accessible:'× Вероятно недоступно',likely_accessible:'◇ Вероятно доступно'};
const facts = {wheelchair_access:'Доступ на коляске',entrance_step_free:'Вход без ступеней',entrance_ramp:'Пандус для коляски',ramp_present:'Пандус',door_width:'Ширина двери',access_description:'Описание доступа',floor_level:'Уровень',kerb_type:'Бордюр',step_count:'Ступени',stairs_present:'Лестница',accessible_toilet:'Доступный туалет',surface_type:'Покрытие',door_automatic:'Автоматическая дверь',elevator_present:'Лифт',parking_accessible:'Доступная парковка',barrier_present:'Препятствия'};
const categories = {pharmacy:'Аптека',cafe:'Кафе',restaurant:'Ресторан',supermarket:'Супермаркет',hospital:'Больница',clinic:'Клиника',museum:'Музей',mall:'Торговый центр / рынок',park:'Парк',library:'Библиотека',metro_station:'Станция',bank:'Банк',post_office:'Почта',government:'Госучреждение',unknown:'Категория не указана'};
const advice = {good_option:'Можно рассмотреть этот вариант, предварительно уточнив важные для вас условия.',verify_first:'Перед поездкой уточните условия у организации.',choose_alternative:'Рассмотрите альтернативу: в источнике есть сведения об ограничениях.',do_not_rely:'Недостаточно данных, чтобы полагаться на оценку.'};
let map, layer, circle, reports = [], markers = [], selected = -1, controller, generation = 0;
let working = false;
const responseCache = new Map(); // Successful real responses only, confined to this tab.
let cachedFallback = null;
const mode = () => document.querySelector('[name=mode]:checked').value;
function status(text, error=false) { $('status').textContent=text; $('status').classList.toggle('error',error); }
function busy(value) { working=value; $('submit').disabled=value; $('cancel').hidden=!value; $('results').setAttribute('aria-busy',String(value)); document.querySelectorAll('#candidate-list button').forEach(button=>button.disabled=value); }
function cancel() { generation++; controller?.abort(); busy(false); }
async function request(path, signal) {
  const cacheable = /\/search\/area\?|\/places\/osm\//.test(path);
  const saved = responseCache.get(path);
  if(cacheable && saved && Date.now()-saved.at<300000) return structuredClone(saved.data);
  try {
  let response;
  try { response = await fetch(path, {signal}); }
  catch(error) { if(error.name==='AbortError') throw error; throw new Error('Нет связи с сервером. Проверьте подключение и повторите поиск.'); }
  const data = await response.json().catch(() => {throw new Error('Геосервис вернул некорректный ответ. Повторите позже.');});
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Не удалось выполнить запрос. Проверьте параметры и попробуйте снова.');
  if(cacheable) {
    responseCache.delete(path);
    responseCache.set(path,{data:structuredClone(data),at:Date.now()});
    if(responseCache.size>32) responseCache.delete(responseCache.keys().next().value);
  }
  return data;
  } catch(error) {
    if(error.name!=='AbortError' && saved && Date.now()-saved.at<86400000) {
      cachedFallback=saved.at;
      const copy=structuredClone(saved.data);
      (Array.isArray(copy.results)?copy.results:[copy]).forEach(report=>report._saved_at=saved.at);
      return copy;
    }
    throw error;
  }
}
async function run(work, budget=65000) {
  if(working) return; // Do not restart an in-flight request on repeated candidate clicks.
  cachedFallback=null;
  cancel(); const token = generation; const active = new AbortController(); controller=active; busy(true);
  const timeout = setTimeout(() => active.abort(), budget);
  try { await work(active.signal, token); }
  catch (error) { if(token===generation) status(error.name==='AbortError' ? 'Ожидание завершено. Попробуйте повторить поиск.' : error.message, true); }
  finally { clearTimeout(timeout); if(token===generation) {busy(false); if(cachedFallback) status(`Обновление не удалось. Показана сохранённая копия, загруженная ${new Date(cachedFallback).toLocaleString('ru-RU')}. Это не актуальная проверка.`,true);} }
}
function resetResults() {
  reports=[]; selected=-1; markers=[]; layer?.clearLayers(); if(circle){circle.remove();circle=null;}
  $('detail').hidden=true; $('results').replaceChildren(); $('result-count').textContent='0';
  $('result-context').textContent='Новый поиск'; $('candidates').hidden=true;
}
function badge(report) { const v=report.scoring.verdict;return `<span class="badge ${esc(v)}">${esc(verdicts[v]||verdicts.unknown)}</span>`; }
function renderReports(items, context, origin=null) {
  reports=items; selected=-1; markers=[]; layer?.clearLayers(); $('detail').hidden=true;
  $('result-context').textContent=context; $('result-count').textContent=String(items.length);
  $('results').innerHTML=items.length ? '' : '<p class="empty">В источнике не найдено мест по этим условиям. Попробуйте другую категорию, радиус или адрес. Это не означает, что мест нет.</p>';
  items.forEach((report,index) => {
    const button=document.createElement('button'); button.className='result'; button.type='button'; button.setAttribute('aria-pressed','false');
    button.innerHTML=`<strong>${index+1}. ${esc(report.name)}</strong><small>${esc(categories[report.category]||report.category)}</small>${badge(report)}<small>Поддержка оценки данными: ${esc(confidenceLabels[report.scoring.confidence]||'не указана')}</small>`;
    button.addEventListener('click',()=>selectReport(index)); $('results').append(button);
    if(map) {
      const marker=L.marker([report.lat,report.lon],{icon:pin(report,index,false),title:`${index+1}. ${report.name}: ${verdicts[report.scoring.verdict]}`,alt:`Открыть ${report.name}`,keyboard:true}).addTo(layer);
      marker.on('click',()=>selectReport(index)); markers.push(marker);
    }
  });
  if(map) {
    if(circle){circle.remove();circle=null;}
    if(origin) circle=L.circle([origin.lat,origin.lon],{radius:Number($('radius').value),color:'#155e55',weight:1,fillOpacity:.035,interactive:false}).addTo(map);
    if(items.length) map.fitBounds(L.latLngBounds(items.map(p=>[p.lat,p.lon])),{padding:[35,35],maxZoom:16});
    else if(origin) map.fitBounds(circle.getBounds());
  }
  status(items.length ? `Найдено мест: ${items.length}. Выберите место в списке.` : 'Поиск завершён. Мест по этим условиям не найдено.');
  $('results-title').focus({preventScroll:true});
}
function pin(report,index,active) { return L.divIcon({className:`pin ${report.scoring.verdict}${active?' selected':''}`,html:`<span>${index+1}</span>`,iconSize:[32,32],iconAnchor:[16,16]}); }
function evidenceLabel(item) {
  if (item.fact_key === 'step_count' && item.scope === 'entrance') return 'Количество ступеней у указанного входа';
  if (item.source_tag === 'entrance') return 'Тип входа';
  if (item.source_tag === 'capacity:disabled') return 'Выделенные парковочные места';
  return facts[item.fact_key] || item.fact_key;
}
function selectReport(index) {
  selected=index;
  [...$('results').children].forEach((el,i)=>el.setAttribute('aria-pressed',String(i===index)));
  markers.forEach((marker,i)=>marker.setIcon(pin(reports[i],i,i===index)));
  const p=reports[index], s=p.scoring, source=`https://www.openstreetmap.org/${p.osm_type}/${p.osm_id}`;
  if(map) map.panTo([p.lat,p.lon]);
  const list = values => `<ul>${values.map(value=>`<li>${esc(value)}</li>`).join('')}</ul>`;
  const present=p.evidence.filter(e=>e.present);
  $('detail').innerHTML=`<div class="detail-header"><div><p class="eyebrow">КАРТОЧКА МЕСТА · ${esc(categories[p.category]||p.category)}</p><h2 id="detail-title" tabindex="-1">${esc(p.name)}</h2>${badge(p)}</div><button type="button" id="close-detail" aria-label="Закрыть карточку">Закрыть</button></div>
    <p>${esc(advice[s.decision_advice]||advice.verify_first)}</p><p class="hint">Поддержка оценки данными: ${esc(confidenceLabels[s.confidence])}. Это не проверка доступности на месте.</p>
    <div class="detail-columns"><div><h3>Что указано в источнике</h3>${present.length?list(present.map(e=>`${evidenceLabel(e)}: ${e.raw_value} (запись OSM, не подтверждена обследованием)`)):'<p>Сведений о доступности нет.</p>'}<div class="risk-box"><h3>Препятствия и риски</h3>${s.risks.length?list(s.risks.map(translateRisk)):'<p>В данных не выявлены явные риски. Это не подтверждает отсутствие препятствий.</p>'}</div></div>
    <div><h3>Что остаётся неизвестным</h3>${s.unknowns.length?list(s.unknowns.map(key=>facts[key]||key)):'<p>Проверьте, подходят ли указанные условия лично вам.</p>'}<h3>Для вашей коляски</h3><p>Сравните свободную ширину двери с габаритами вашей коляски. Уклон пандуса, размеры и грузоподъёмность лифта требуют уточнения. Уточните эти параметры и необходимость помощи — особенно для электрической коляски.</p></div></div>
    <details><summary>Исходные сведения OSM (${present.length})</summary><ul class="evidence">${present.map(e=>`<li><strong>${esc(evidenceLabel(e))}</strong>: ${esc(e.raw_value)}<br>${esc(e.source_detail)}<br>Интерпретация: ${esc({yes:'да',no:'нет',limited:'ограничено',unknown:'не определена'}[e.interpreted_value])}. Сведения не подтверждены обследованием.</li>`).join('')}</ul></details>
    <p><a href="${source}" target="_blank" rel="noopener">Источник: объект OpenStreetMap ↗</a> · <a href="${source}/history" target="_blank" rel="noopener">История правок ↗</a></p>
    <p class="hint">Последняя правка объекта: ${esc(p.provenance.osm_last_edit ? new Date(p.provenance.osm_last_edit).toLocaleDateString('ru-RU') : 'неизвестна')}. Дата правки не является датой проверки доступности.<br>${demoMode?'Извлечено из локального снимка':'Сведения получены'}: ${esc(new Date(p.provenance.collected_at).toLocaleString('ru-RU'))}. Координаты: ${p.lat.toFixed(5)}, ${p.lon.toFixed(5)}.</p>`;
  $('detail').hidden=false; $('close-detail').onclick=closeDetail;
  if(p._saved_at) $('detail').insertAdjacentHTML('afterbegin',`<p class="risk-box">Сохранённая копия от ${esc(new Date(p._saved_at).toLocaleString('ru-RU'))}. Обновление не удалось; это не актуальная проверка.</p>`);
  $('detail-title').focus({preventScroll:true}); $('detail').scrollIntoView({block:'start'});
}
function closeDetail() { $('detail').hidden=true; $('results').children[selected]?.focus(); }
function translateRisk(text) {
  const translations = [
    ['Step-free entrance','Вход без ступеней не подтверждён. Уточните перед поездкой.'],
    ['Sources report steps','Источники сообщают о ступенях или препятствии. Уточните возможность прохода.'],
    ['Some source ages','Возраст части сведений неизвестен; доступность не проверена.'],
    ['Some source records','Некоторым записям более двух лет. Это возраст данных, а не дата обследования.'],
    ['An OSM edit','Дата правки OSM не подтверждает проверку доступности.'],
    ['Entrance and step','Сведения могут относиться к разным входам. Уточните, какой вход доступен. Это возможный риск, а не подтверждённое противоречие.'],
    ['No interpretable','Нет сведений о доступности, которые можно однозначно интерпретировать.'],
    ['Accessibility and barrier','Сведения о доступности и препятствиях не определяют пригодный вход. Уточните доступ перед поездкой.'],
    ['Entrance details','Характеристики входа не подтверждены.'],
    ['The source reports limited','Источник сообщает об ограниченной доступности. Уточните конкретные ограничения.'],
    ['Source reports are insufficient','Сведений источника недостаточно для общей оценки доступности на коляске.'],
  ];
  if(text.startsWith('Differing source reports for ')) return `Источники расходятся: ${facts[text.split(' for ')[1].split(';')[0]]||'характеристика доступности'}. Применимость сведений необходимо уточнить.`;
  if (/[А-Яа-яЁё]/.test(text)) return text;
  return translations.find(([prefix])=>text.startsWith(prefix))?.[1] || 'Данных недостаточно для надёжного вывода. Уточните условия посещения и исходные сведения ниже.';
}
function showLocatedPlace(item) {
  if(circle){circle.remove();circle=null;}
  layer?.clearLayers(); markers=[]; reports=[]; selected=-1;
  if(map) {
    map.setView([item.lat,item.lon],16);
    L.marker([item.lat,item.lon],{title:item.display_name}).addTo(layer);
  }
  $('result-count').textContent='1';
  $('result-context').textContent=item.display_name;
  $('results').innerHTML=`<p class="empty"><strong>${esc(item.display_name)}</strong><br>Место найдено. Сведения о доступности ещё не получены. При ошибке повторите выбор результата выше.</p>`;
  $('detail').hidden=false;
  $('detail').innerHTML=`<h2 id="detail-title" tabindex="-1">${esc(item.display_name)}</h2><p>Оценка недоступна: сведения об объекте ещё не загружены. Это не означает отсутствия данных в OSM или недоступности места.</p><a href="https://www.openstreetmap.org/${item.osm_type}/${item.osm_id}" target="_blank" rel="noopener">Открыть объект в OpenStreetMap</a>`;
}
async function nearby(location,signal,token) {
  status('Ищем места и сведения о доступности…');
  if(!reports.length) {
    if(map) map.setView([location.lat,location.lon],14);
    $('result-context').textContent=location.display_name||'Ваше местоположение';
    $('results').innerHTML='<p class="empty">Местоположение определено. Данные о местах ещё не получены.</p>';
  } else status('Ищем места… Пока показаны результаты предыдущего поиска.');
  const params=new URLSearchParams({lat:location.lat,lon:location.lon,category:$('category').value,radius_m:$('radius').value});
  const data=await request(`/api/v1/search/area?${params}`,signal);
  if(token!==generation)return;
  $('candidates').hidden=true;
  renderReports(data.results,`${location.display_name||'Рядом с вами'} · ${$('radius').selectedOptions[0].textContent}. Показаны все возвращённые объекты; каталог OSM неполон.`,location);
}
function candidates(items,searchMode) {
  $('candidate-list').replaceChildren(); $('candidates').hidden=!items.length;
  if(!items.length) { status('Ничего не найдено. Добавьте город или уточните название.',true);return; }
  items.forEach(item=>{
    const li=document.createElement('li'), button=document.createElement('button');button.type='button';button.textContent=item.display_name;
    button.onclick=()=>run(async(signal,token)=>{
      if(searchMode==='address') return nearby(item,signal,token);
      if(!['node','way','relation'].includes(item.osm_type)||!item.osm_id) throw new Error('У результата нет объекта OSM. Попробуйте поиск по адресу.');
      status('Загружаем карточку выбранного объекта…');
      showLocatedPlace(item);
      const report=await request(`/api/v1/places/osm/${item.osm_type}/${item.osm_id}`,signal);
      if(token!==generation)return;
      $('candidates').hidden=true;renderReports([report],item.display_name);selectReport(0);
    });li.append(button);$('candidate-list').append(li);
  });
  status(`Найдено вариантов: ${items.length}. Выберите подходящий. Это не полный каталог организаций.`);
  $('candidates-title').focus();
}
function geolocate() {
  return new Promise((resolve,reject)=>{
    if(!navigator.geolocation) return reject(new Error('Геолокация недоступна. Используйте поиск по адресу.'));
    if(!window.isSecureContext) return reject(new Error('Геолокация требует HTTPS или localhost. Используйте поиск по адресу.'));
    navigator.geolocation.getCurrentPosition(p=>resolve({lat:p.coords.latitude,lon:p.coords.longitude,display_name:`Ваше местоположение (точность около ${Math.round(p.coords.accuracy)} м)`}),e=>reject(new Error(({1:'Доступ к геолокации запрещён. Разрешите его в браузере или введите адрес.',2:'Не удалось определить местоположение. Введите адрес.',3:'Время определения местоположения истекло. Повторите или введите адрес.'})[e.code]||'Геолокация недоступна.')),{timeout:12000,maximumAge:60000,enableHighAccuracy:false});
  });
}
async function loadDemo() {
  try {
    const data = await request('/api/v1/demo');
    $('snapshot-date').textContent = 'Дата снимка OSM: ' + new Date(data.snapshot_at).toLocaleDateString('ru-RU',{timeZone:'UTC'});
    renderReports(data.results, 'Выборка в радиусе 650 м от кампуса.');
  } catch {
    status('Не удалось открыть сохранённую подборку. Проверьте локальный сервер и обновите страницу.', true);
  }
}

document.addEventListener('keydown',event=>{if(event.key==='Escape'&&!$('detail').hidden)closeDetail();});
if (demoMode) {
  loadDemo();
} else {
$('search-form').addEventListener('submit',event=>{
  event.preventDefault(); if(working)return; const searchMode=mode();$('candidates').hidden=true;
  run(async(signal,token)=>{
    if(searchMode==='geo') {status('Ожидаем разрешение на геолокацию…');const location=await geolocate();if(token===generation) await nearby(location,signal,token);return;}
    const query=$('query').value.trim();if(query.length<2) throw new Error('Введите не менее двух символов.');
    status('Ищем варианты адреса или названия…');
    const items=await request(`/api/v1/search/locations?${new URLSearchParams({query})}`,signal);
    if(token===generation)candidates(items,searchMode);
  }, searchMode==='geo'?80000:65000);
});
document.querySelectorAll('[name=mode]').forEach(input=>input.addEventListener('change',()=>{
  cancel(); $('candidates').hidden=true; const m=mode();$('query-field').hidden=m==='geo';$('query').required=m!=='geo';$('filters').hidden=m==='place';
  document.querySelector('label[for=query]').textContent=m==='place'?'Название и город':'Адрес с городом';
  $('query').placeholder=m==='place'?'Например, Пушкинский музей, Москва':'Например, Москва, Тверская, 8';
  $('submit').textContent=m==='geo'?'Определить и найти':'Найти места';
  $('search-hint').textContent=m==='place'?'Ищем конкретный объект без ограничения по категориям. Укажите город для более точного поиска.':m==='geo'?'После разрешения браузера найдём места в выбранном радиусе.':'Выберите подходящий адрес из результатов. Затем покажем места рядом.';
  status('Настройте поиск и нажмите кнопку.');
}));
['category','radius'].forEach(id=>$(id).addEventListener('change',()=>{
  cancel(); status('Параметры изменены. Нажмите «Найти места», чтобы обновить результаты.');
}));
$('cancel').onclick=()=>{cancel();status('Поиск отменён.');};
(async()=>{
  try {
    if(!window.L)throw new Error('Библиотека карты не загрузилась. Список и карточки доступны; проверьте соединение и обновите страницу.');
    const config=await request('/api/v1/config');
    map=L.map('map',{scrollWheelZoom:false}).setView([55.751,37.618],11);
    L.tileLayer(config.tile_url,{maxZoom:19,attribution:config.tile_attribution}).on('tileerror',()=>{ $('map-error').hidden=false;$('map-error').textContent='Не удалось загрузить часть карты. Пользуйтесь списком результатов.'; }).addTo(map);
    layer=L.layerGroup().addTo(map);
    if(reports.length)renderReports(reports,$('result-context').textContent);
  } catch(error) {$('map-error').hidden=false;$('map-error').textContent=error.message;}
})();
}
