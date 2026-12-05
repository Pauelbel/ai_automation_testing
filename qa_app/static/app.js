'use strict';
const q = (name) => document.getElementById(name);
const el = (tag, text, cls) => {const node=document.createElement(tag); if(text!=null) node.textContent=text; if(cls) node.className=cls; return node;};
const demoUrl = location.origin + '/demo';
const actions = {goto:'Открыть страницу', click:'Нажать', fill:'Заполнить', press:'Нажать клавишу', check:'Отметить', uncheck:'Снять отметку', select_option:'Выбрать вариант', visible:'Проверить видимость', has_text:'Проверить текст'};
const locatorKinds = {role:'Роль',text:'Текст',label:'Подпись',placeholder:'Подсказка',test_id:'Test ID',title:'Title',alt:'Alt',css:'CSS'};
const needsValue = new Set(['goto','fill','press','select_option','has_text']);
let cases=[], runs=[], steps=[], active=null, polling=null, selected=new Set();
let repairTarget=null, candidate=null;
q('record-url').value=demoUrl;
q('suggest-url').value=demoUrl;
q('old-locator').value=JSON.stringify({by:'role',value:'button',name:'Включить проверку',exact:true},null,2);

async function api(url, method='GET', body){
  const res = await fetch(url,{method,headers:body===undefined?undefined:{'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body)});
  const data = await res.json();
  if (!res.ok) throw Error(typeof data.detail==='string'?data.detail:'Не удалось выполнить действие.');
  return data;
}
function notice(text, bad=false){
  q('notice').hidden=!text;
  q('notice').textContent=text || '';
  q('notice').className=bad?'bad':'';
}
function work(fn){return async (event)=>{event?.preventDefault();try{await fn();}catch(e){notice(e.message || 'Ошибка.',true);}}}
function button(label, fn, cls='subtle'){const b=el('button',label,cls);b.type='button';b.addEventListener('click',work(fn));return b;}
function option(value,label){const node=el('option',label);node.value=value;return node;}
function label(name, control){const l=el('label',name);l.append(control);return l;}
function field(value,onChange,attrs={}){
  const x=el('input'); x.value=value??'';
  Object.assign(x,attrs); x.addEventListener('input',()=>{onChange(x.value);syncJson();});
  return x;
}
function selectField(values, value, change){
  const x=el('select'); Object.entries(values).forEach(([k,v])=>x.append(option(k,v)));
  x.value=value; x.addEventListener('change',()=>change(x.value)); return x;
}
function paintTabs(){
  let target=location.hash.slice(1);
  if(!['tests','runs','ollama'].includes(target))target='tests';
  document.querySelectorAll('.view').forEach(x=>x.hidden=x.id!==target);
  document.querySelectorAll('[data-tab]').forEach(x=>x.dataset.tab===target?x.setAttribute('aria-current','page'):x.removeAttribute('aria-current'));
  if(target==='runs') work(loadRuns)();
  if(target==='ollama') work(loadModels)();
}
window.addEventListener('hashchange',paintTabs);

async function loadCases(){
  cases=await api('/api/cases');
  selected=new Set([...selected].filter(id=>cases.some(x=>x.id===id&&x.role==='test')));
  const root=q('cases');root.replaceChildren();
  for(const [role,title] of [['test','Тесты'],['precondition','Предусловия']]){
    root.append(el('h3',title));
    const list=el('ul',null,'case-list'); const items=cases.filter(x=>x.role===role);
    if(!items.length)list.append(el('li','Пока пусто.'));
    for(const entry of items){
      const li=el('li');const group=el('div',null,'row');
      const name=el('strong',entry.name);
      if(role==='test'){
        const check=el('input');check.type='checkbox';check.checked=selected.has(entry.id);check.setAttribute('aria-label','Выбрать '+entry.name);
        check.addEventListener('change',()=>{check.checked?selected.add(entry.id):selected.delete(entry.id);q('start-run').disabled=!selected.size;});
        group.append(check);
      }
      group.append(name,el('small',entry.steps.length+' шаг.'));
      li.append(group,button('Править',()=>edit(entry)));list.append(li);
    }
    root.append(list);
  }
  q('start-run').disabled=!selected.size;
}
function newStep(action='goto'){
  return {action,title:actions[action],locator:action==='goto'?null:{by:'role',value:'button',name:null,exact:true},value:action==='goto'?(q('case-url').value||demoUrl):needsValue.has(action)?'':null,secret:null};
}
function syncJson(){q('steps-json').value=JSON.stringify(steps,null,2);}
function move(i,d){
  if(i+d<0||i+d>=steps.length)return;
  [steps[i],steps[i+d]]=[steps[i+d],steps[i]];
  paintSteps();
}
function paintSteps(){
  const root=q('step-list');root.replaceChildren();
  steps.forEach((s,i)=>{
    const row=el('div',null,'step-row'), top=el('div',null,'topline'), tools=el('div',null,'step-tools');
    const up=button('↑',()=>move(i,-1));up.disabled=i===0;up.setAttribute('aria-label','Поднять шаг '+(i+1));
    const down=button('↓',()=>move(i,1));down.disabled=i===steps.length-1;down.setAttribute('aria-label','Опустить шаг '+(i+1));
    tools.append(up,down,button('Удалить',()=>{steps.splice(i,1);paintSteps();},'danger'));
    top.append(el('strong','Шаг '+(i+1)),tools);
    const grid=el('div',null,'grid-fields');
    grid.append(label('Действие',selectField(actions,s.action,(v)=>{steps[i]=newStep(v);paintSteps();})),
      label('Описание в отчёте',field(s.title,v=>s.title=v,{required:true,maxLength:180})));
    if(s.locator){
      const l=s.locator;
      grid.append(label('Тип локатора',selectField(locatorKinds,l.by,v=>{l.by=v;l.name=null;paintSteps();})),
        label('Значение локатора',field(l.value,v=>l.value=v,{required:true,maxLength:1000})));
      if(l.by==='role')grid.append(label('Доступное имя',field(l.name,v=>l.name=v||null)));
      const exact=el('input');exact.type='checkbox';exact.checked=l.exact!==false;exact.addEventListener('change',()=>{l.exact=exact.checked;syncJson();});
      if(!['test_id','css'].includes(l.by))grid.append(label('Точное совпадение',exact));
      if(active)tools.append(button('Ollama',()=>{
        const saved=cases.find(x=>x.id===active);
        if(!saved||saved.name!==q('case-name').value.trim()||saved.url!==q('case-url').value.trim()||
          saved.role!==q('case-role').value||saved.precondition!==(q('precondition').value||null)||
          JSON.stringify(saved.steps)!==JSON.stringify(steps))throw Error('Сначала сохрани текущие правки.');
        openSuggestion({case_id:active,step_index:i,title:s.title,url:saved.url,locator:l},'Уточнить локатор для этого действия');
      }));
    }
    if(needsValue.has(s.action)&&!s.secret)grid.append(label(s.action==='goto'?'Адрес страницы':'Значение',field(s.value,v=>s.value=v,{required:s.action!=='fill',maxLength:2048})));
    if(s.action==='fill')grid.append(label('Переменная окружения вместо текста',field(s.secret,v=>{s.secret=v||null;if(v)s.value=null;else if(s.value==null)s.value='';},{placeholder:'Например QA_PASSWORD'})));
    row.append(top,grid);root.append(row);
  });
  syncJson();
}
function edit(current){
  active=current?.id??null;
  q('case-name').value=current?.name??'';q('case-url').value=current?.url??demoUrl;
  steps=current?structuredClone(current.steps):[newStep()];
  q('case-role').value=current?.role??'test';
  q('precondition').replaceChildren(option('','Без предусловия'));
  for(const entry of cases.filter(x=>x.role==='precondition'&&x.id!==active))q('precondition').append(option(entry.id,entry.name));
  q('precondition').value=current?.precondition??'';q('precondition').disabled=q('case-role').value==='precondition';
  q('delete-case').hidden=!active;q('editor').hidden=false;paintSteps();q('editor').scrollIntoView({block:'start'});q('case-name').focus({preventScroll:true});
}
q('case-role').addEventListener('change',()=>{q('precondition').disabled=q('case-role').value==='precondition';if(q('precondition').disabled)q('precondition').value='';});
q('add-step').addEventListener('click',()=>{steps.push(newStep('visible'));paintSteps();});
q('load-json').addEventListener('click',work(async()=>{
  const parsed=JSON.parse(q('steps-json').value);
  if(!Array.isArray(parsed)||parsed.length>150||parsed.some(s=>!s||!Object.hasOwn(actions,s.action)||typeof s.title!=='string'))throw Error('Нужен список шагов поддерживаемых типов.');
  steps=parsed;paintSteps();notice('Шаги обновлены в редакторе. Сохрани тест, чтобы применить изменения.');
}));
q('close-edit').addEventListener('click',()=>{q('editor').hidden=true;});
q('new-case').addEventListener('click',()=>edit(null));
q('edit-case').addEventListener('submit',work(async()=>{
  const data={name:q('case-name').value.trim(),url:q('case-url').value.trim(),role:q('case-role').value,precondition:q('precondition').value||null,steps};
  await api(active?'/api/cases/'+active:'/api/cases',active?'PUT':'POST',data);
  await loadCases();q('editor').hidden=true;notice('Тест сохранён.');
}));
q('delete-case').addEventListener('click',work(async()=>{
  if(!active||!confirm('Удалить сценарий? Старые прогоны сохранятся.'))return;
  await api('/api/cases/'+active,'DELETE');q('editor').hidden=true;await loadCases();notice('Сценарий удалён.');
}));
q('demo-case').addEventListener('click',work(async()=>{const item=await api('/api/demo-case','POST',{});selected.add(item.id);await loadCases();notice('Демо добавлено и выбрано для запуска.');}));

async function recording(){
  const {status}=await api('/api/recording');
  q('record-actions').hidden=status==='idle';
  q('finish').disabled=q('cancel').disabled=status==='recording';
  q('record').querySelector('button').disabled=status!=='idle';
  q('record-state').textContent={idle:'',recording:'Идёт запись. Чтобы сохранить действия, закрой окно браузера записи.',finished:'Окно закрыто. Теперь можно сохранить или отменить запись.'}[status];
  if(status==='recording'&&!polling)polling=setInterval(work(recording),1200);
  if(status!=='recording'&&polling){clearInterval(polling);polling=null;}
}
q('record').addEventListener('submit',work(async()=>{await api('/api/recording/start','POST',{url:q('record-url').value});await recording();notice('Playwright запускает окно записи.');}));
q('finish').addEventListener('click',work(async()=>{const item=await api('/api/recording/finish','POST',{name:q('record-name').value.trim()||'Новый UI-тест'});await recording();await loadCases();notice('Запись сохранена. Проверь шаги перед запуском.');edit(item);}));
q('cancel').addEventListener('click',work(async()=>{await api('/api/recording','DELETE');await recording();notice('Запись отменена.');}));

q('start-run').addEventListener('click',work(async()=>{
  const b=q('start-run');b.disabled=true;notice('Идёт прогон и сборка отчёта.');
  try{const run=await api('/api/runs','POST',{tests:[...selected],headed:q('headed').checked});location.hash='runs';await loadRuns();notice(run.error||'Прогон завершён.',Boolean(run.error));}
  finally{b.disabled=!selected.size;}
}));
function stepRows(steps){
  if(!steps?.length)return el('p','Шагов нет.');
  const list=el('ol');
  for(const step of steps){
    const row=el('li',step.name+' · '+(step.status==='passed'?'прошёл':'упал'),step.status==='passed'?'good':'bad');
    if(step.statusDetails?.message)row.append(el('small',' '+step.statusDetails.message));
    if(step.steps?.length)row.append(stepRows(step.steps));
    list.append(row);
  }
  return list;
}
async function loadRuns(){
  runs=await api('/api/runs');const box=q('run-list');box.replaceChildren();
  if(!runs.length)box.append(el('p','Записей пока нет.'));
  for(const run of runs){
    const card=el('section',null,'panel run'),head=el('div',null,'topline');
    const passed=run.tests.filter(t=>t.status==='passed').length;
    head.append(el('strong',new Date(run.date).toLocaleString('ru-RU')+' · '+passed+' из '+run.tests.length+' прошли'));
    if(run.report){const a=el('a','Скачать Allure HTML','button subtle');a.href='/api/runs/'+run.id+'/report';head.append(a);}
    card.append(head);
    if(run.error)card.append(el('p',run.error,'bad'));
    for(const t of run.tests){
      const detail=el('details',null,'test-result');detail.append(el('summary',t.name+' · '+(t.status==='passed'?'Пройден':'Упал'),t.status==='passed'?'good':'bad'));
      if(t.preconditions.length){detail.append(el('h3','Предусловия'),stepRows(t.preconditions));}
      detail.append(el('h3','Шаги теста'),stepRows(t.steps));
      if(t.error)detail.append(el('p',t.error,'bad'));
      if(t.screenshot){const img=el('img',null,'capture');img.alt='Скриншот падения';img.loading='lazy';img.src='/api/runs/'+run.id+'/screenshot/'+t.screenshot;detail.append(img);}
      if(t.repair)detail.append(button('Подобрать локатор в Ollama',()=>openSuggestion(t.repair,t.error)));
      card.append(detail);
    }
    box.append(card);
  }
}
function openSuggestion(target, explanation){
  repairTarget=structuredClone(target);candidate=null;q('review-suggestion').hidden=true;q('suggest-result').hidden=true;
  q('suggest-url').value=target.url;q('old-locator').value=JSON.stringify(target.locator,null,2);
  q('intent').value=(target.title+': '+explanation).slice(0,700);
  q('excerpt').value='';location.hash='ollama';
}
function sameLocator(a,b){
  return a&&b&&['by','value','exact','name'].every(key=>(a[key]??null)===(b[key]??null));
}
q('review-suggestion').addEventListener('click',work(async()=>{
  if(!candidate||!repairTarget)return;
  await loadCases();
  const saved=cases.find(x=>x.id===repairTarget.case_id);
  const old=saved?.steps?.[repairTarget.step_index];
  if(!old||old.title!==repairTarget.title||saved.url!==repairTarget.url||!sameLocator(old.locator,repairTarget.locator))throw Error('Шаг изменился после прогона. Открой актуальный сценарий и запроси новую подсказку.');
  location.hash='tests'; paintTabs(); edit(saved);
  steps[repairTarget.step_index].locator=structuredClone(candidate);
  paintSteps();
  notice('Локатор подставлен в редактор. Проверь и сохрани тест, если подходит.');
}));
async function loadModels(){
  const data=await api('/api/ollama/models');const s=q('model-choice');
  s.replaceChildren(...data.models.map(n=>option(n,n)));
  if(data.models.includes(data.selected))s.value=data.selected;
  if(!data.models.length)s.append(option('','Нет доступных моделей'));s.disabled=!data.models.length;
  q('select-model').disabled=s.disabled;
  q('model-state').textContent=data.error||(!data.models.length?'Ollama подключена, но список установленных моделей пуст.':data.selected?'Выбрана: '+data.selected:'Выбери модель для подсказок.');
}
q('select-model').addEventListener('click',work(async()=>{await api('/api/ollama/model','PUT',{model:q('model-choice').value});await loadModels();}));
q('refresh-model').addEventListener('click',work(loadModels));
q('suggest').addEventListener('submit',work(async()=>{
  const b=q('suggest').querySelector('button');b.disabled=true;q('suggest-result').hidden=true;q('review-suggestion').hidden=true;candidate=null;notice('Ollama подбирает локатор. Тест не меняется.');
  try{
    const request={url:q('suggest-url').value,locator:JSON.parse(q('old-locator').value),description:q('intent').value,excerpt:q('excerpt').value};
    const out=await api('/api/ollama/suggest','POST',request);
    if(repairTarget&&repairTarget.url===request.url&&sameLocator(repairTarget.locator,request.locator)){
      candidate=out.candidate;q('review-suggestion').hidden=false;
    }
    q('suggest-result').textContent=JSON.stringify(out.candidate,null,2)+'\n\n'+(out.verification.matches===null?'Не удалось проверить на странице':'Совпадений: '+out.verification.matches+'; одно видимое совпадение: '+(out.verification.visible?'да':'нет'));
    q('suggest-result').hidden=false;notice('Подсказка готова. Проверь элемент вручную перед заменой.');
  }finally{b.disabled=false;}
}));
paintTabs();work(loadCases)();work(recording)();
