const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
function setup(extra={}){
  const elements=new Map();
  const get=id=>{if(!elements.has(id))elements.set(id,{children:[],classList:{toggle(){}},addEventListener(){},focus(){},setAttribute(){}});return elements.get(id);};
  const context=vm.createContext({document:{getElementById:get,querySelectorAll:()=>[],addEventListener(){}},window:{},console,structuredClone,AbortController,setTimeout,clearTimeout,URLSearchParams,...extra});
  vm.runInContext(fs.readFileSync('app/static/app.js','utf8'),context);
  return {context,get};
}
test('located place survives unavailable report without invented assessment',()=>{
  const {context,get}=setup();
  vm.runInContext(`showLocatedPlace({lat:55,lon:37,osm_type:'node',osm_id:123,display_name:'<img src=x>'})`,context);
  assert.match(get('detail').innerHTML,/сведения об объекте ещё не загружены/);
  assert.match(get('detail').innerHTML,/openstreetmap.org\/node\/123/);
  assert.ok(!get('detail').innerHTML.includes('<img'));
  assert.ok(!get('detail').innerHTML.includes('badge'));
  assert.equal(get('result-count').textContent,'1');
});
test('successful real response reused, expired cache labelled on 503, never cache errors',async()=>{
  let calls=0, fail=false;
  const {context}=setup({fetch:async()=>{calls++;return {ok:!fail,json:async()=>fail?{detail:'Перегрузка'}:{results:[{osm_id:9}],total:1}};}});
  await vm.runInContext(`request('/api/v1/search/area?lat=55')`,context);
  await vm.runInContext(`request('/api/v1/search/area?lat=55')`,context);
  assert.equal(calls,1);
  vm.runInContext(`responseCache.values().next().value.at -= 310000`,context);
  fail=true;
  const result=await vm.runInContext(`request('/api/v1/search/area?lat=55')`,context);
  assert.equal(result.total,1);
  assert.ok(vm.runInContext('cachedFallback',context));
  await assert.rejects(vm.runInContext(`request('/api/v1/search/area?lat=66')`,context),/Перегрузка/);
  assert.equal(vm.runInContext('responseCache.size',context),1);
});
test('double click does not restart in-flight work',async()=>{
  let finish, calls=0;
  const {context}=setup({work:()=>{calls++;return new Promise(resolve=>finish=resolve);}});
  const first=vm.runInContext('run(work)',context);
  await vm.runInContext('run(work)',context);
  assert.equal(calls,1);finish();await first;
  assert.equal(vm.runInContext('working',context),false);
});
test('429 without prior success stays a failure and does not retry',async()=>{
  let calls=0;
  const {context}=setup({fetch:async()=>{calls++;return {ok:false,json:async()=>({detail:'429'})};}});
  await assert.rejects(vm.runInContext(`request('/api/v1/search/area?lat=55')`,context),/429/);
  assert.equal(calls,1);
  assert.equal(vm.runInContext('responseCache.size',context),0);
});
test('failed area refresh preserves previous list and selected report',async()=>{
  const {context,get}=setup({fetch:async()=>({ok:false,json:async()=>({detail:'Не удалось получить данные'})})});
  get('category').value='all';get('radius').value='3000';
  get('results').innerHTML='previous list';get('detail').innerHTML='previous detail';
  vm.runInContext(`reports=[{osm_id:42}];selected=0`,context);
  await vm.runInContext(`run((signal,token)=>nearby({lat:55,lon:37},signal,token))`,context);
  assert.equal(get('results').innerHTML,'previous list');
  assert.equal(get('detail').innerHTML,'previous detail');
  assert.equal(vm.runInContext('reports[0].osm_id',context),42);
  assert.match(get('status').textContent,/Не удалось получить/);
});
test('barriers remain warnings in Russian',()=>{
  const {context}=setup();
  assert.match(vm.runInContext(`translateRisk('Sources report steps or a barrier; suitability must be checked.')`,context),/ступенях или препятствии/);
  assert.match(vm.runInContext(`translateRisk('Differing source reports for wheelchair_access; their applicability is unresolved. Verify before visiting.')`,context),/Доступ на коляске/);
});

test('typed source labels and physical risks are preserved in Russian',()=>{
  const {context}=setup();
  assert.equal(vm.runInContext("evidenceLabel({source_tag:'entrance',fact_key:'entrance_step_free'})",context),'Тип входа');
  assert.equal(vm.runInContext("translateRisk('Уточните ширину свободного проёма.')",context),'Уточните ширину свободного проёма.');
});

test('offline demo loads only local reports and opens a low-confidence card from the list',async()=>{
  const {get}=setup();
  get('results').append=button=>get('results').children.push(button);
  get('detail').scrollIntoView=()=>{};
  const report={osm_type:'node',osm_id:1,category:'cafe',name:'Тест',lat:55,lon:37,evidence:[],
    scoring:{verdict:'likely_accessible',confidence:'low',decision_advice:'verify_first',risks:[],unknowns:[]},
    provenance:{collected_at:'2026-08-01T10:00:00Z'}};
  const calls=[];
  setup({document:{body:{dataset:{mode:'demo'}},getElementById:get,addEventListener(){},
    createElement:()=>({setAttribute(){},addEventListener(type,callback){this[type]=callback;}})},
    fetch:async path=>{
      calls.push(path);
      assert.equal(path,'/api/v1/demo');
      return {ok:true,json:async()=>({snapshot_at:'2026-07-21T20:21:50Z',results:[report]})};
    }});
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(get('snapshot-date').textContent,/21\.07\.2026/);
  const button=get('results').children[0];
  assert.match(button.innerHTML,/Вероятно доступно/);
  assert.match(button.innerHTML,/Поддержка оценки данными: низкая/);
  button.click();
  assert.equal(get('detail').hidden,false);
  assert.match(get('detail').innerHTML,/Извлечено из локального снимка/);
  assert.deepEqual(calls,['/api/v1/demo']);
});
