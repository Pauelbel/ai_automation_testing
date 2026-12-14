'use strict';
function setupManual(){
  const dialog=q('manual-dialog'), form=q('manual-form'), source=q('manual-source');
  const status=q('manual-status'), fields=q('manual-fields'), save=q('manual-save');
  const again=q('manual-again'), copy=q('manual-copy'), shortcut=q('case-manual');
  const columns={action:'Действие',data:'Тестовые данные',expected:'Ожидаемый результат'};
  let items=[], current=null, pending=false, generation=0, read=0, dirty=false;
  let sourceItems=[], sourcePage=1, sourceTotal=0, sourceRead=0;
  let editorManual, lookupRead=0, lookupPending=false;
  const linked=id=>items.find(x=>x.source_id===id);
  const title=id=>linked(id)?'Открыть ручной тест':'Создать ручной тест';
  function editorButton(mode,busy){
    shortcut.hidden=mode!=='case'||!cases.some(c=>c.id===active&&c.role==='test');
    shortcut.disabled=busy||lookupPending;
    shortcut.textContent=editorManual===undefined?'Ручной тест':editorManual?'Открыть ручной тест':'Создать ручной тест';
    shortcut.title='Используется сохранённая версия автотеста';
  }
  async function loadShortcut(id){
    const read=++lookupRead;
    editorManual=undefined;lookupPending=true;updateEditorControls();
    try{
      const item=await api('/api/manual/by-source/'+id);
      if(read===lookupRead&&active===id)editorManual=item;
    }finally{
      if(read===lookupRead){lookupPending=false;updateEditorControls();}
    }
  }
  function sources(){
    const available=sourceItems;
    const selected=source.value;
    source.replaceChildren(...available.map(x=>new Option(x.name,x.id)));
    if(available.some(x=>x.id===selected))source.value=selected;
    if(!available.length)source.append(new Option('Сначала сохрани автотест',''));
    q('manual-generate').disabled=!available.length;
    q('manual-generate').textContent=title(source.value);
    editorButton(editor.dataset.mode,editorBusy);
    pageControls(q('manual-source-pages'),sourcePage,sourceTotal,loadSources);
  }
  async function loadSources(page=sourcePage){
    const read=++sourceRead;
    const result=await api('/api/case-page?'+new URLSearchParams({folder:'all',page,size:pageSize}));
    if(read!==sourceRead||location.hash!=='#manual')return;
    const last=Math.max(1,Math.ceil(result.total/pageSize));
    if(page>last){await loadSources(last);return;}
    sourcePage=page;sourceItems=result.items;sourceTotal=result.total;sources();
  }
  source.onchange=()=>q('manual-generate').textContent=title(source.value);
  function paint(){
    const root=q('manual-list');
    sources();
    if(!items.length){root.replaceChildren(el('p','Ручных тестов пока нет.','empty'));return;}
    const {wrap,body}=table(['Название','Автотест','Шагов','Действия'],'Ручные тесты');
    for(const entry of items){
      const row=body.insertRow();
      row.insertCell().append(button(entry.name,()=>open(entry),'text-button'));
      const origin=row.insertCell();
      origin.textContent=entry.source_name||'Без связи';
      if(entry.stale)origin.append(el('small','Автотест изменён','manual-stale'));
      row.insertCell().textContent=entry.steps.length;
      const remove=button('Удалить',()=>openAction({
        heading:'Удалить ручной тест?',description:'«'+entry.name+'». Автотест сохранится.',danger:true,
        run:async()=>{await api('/api/manual/'+entry.id,'DELETE');await load();}
      }));
      remove.setAttribute('aria-label','Удалить '+entry.name);
      row.insertCell().append(remove);
    }
    root.replaceChildren(wrap);
  }
  async function load(){
    if(location.hash!=='#manual')return;
    const version=++read;
    const data=await api('/api/manual');
    if(version===read&&location.hash==='#manual'){items=data;paint();await loadSources();}
  }
  function reset(){
    lookupRead++;lookupPending=false;editorManual=undefined;
    generation++;read++;sourceRead++;sourcePage=1;sourceItems=[];sourceTotal=0;items=[];current=null;dialog.close();form.reset();
    q('manual-list').replaceChildren();q('manual-steps').replaceChildren();
  }
  function rows(){
    const list=q('manual-steps');
    list.replaceChildren();
    const header=el('div',null,'manual-row manual-head');
    for(const name of Object.values(columns))header.append(el('strong',name));
    list.append(header);
    current.steps.forEach((step,i)=>{
      const row=el('div',null,'manual-row');
      for(const [key,name] of Object.entries(columns)){
        const area=wrappingField();
        area.setAttribute('aria-label',name+' '+(i+1));
        area.maxLength=2048;area.required=key==='action';
        area.placeholder=area.required?'Опиши действие':'—';
        area.value=step[key];area.oninput=()=>step[key]=area.value;
        row.append(label(name,area));
      }
      const remove=iconButton('Удалить шаг '+(i+1),binPath,()=>{
        current.steps.splice(i,1);dirty=true;rows();
        list.querySelectorAll('textarea[required]')[Math.min(i,current.steps.length-1)].focus();
      },'subtle');
      remove.disabled=current.steps.length===1;
      row.append(remove);list.append(row);
    });
    q('manual-add').disabled=current.steps.length>=150;
  }
  function show(entry){
    current=structuredClone(entry);
    for(const key of ['name','before','after'])q('manual-'+key).value=current[key];
    rows();fields.hidden=false;
    dirty=false;
    q('manual-heading').textContent=entry.id?'Ручной тест':'Новый ручной тест';
    status.textContent=entry.stale?'Автотест изменён. Проверь актуальность шагов.':'';
    dialog.querySelector('.editor-body').scrollTop=0;
  }
  function busy(value){
    pending=value;fields.inert=value;
    again.disabled=save.disabled=copy.disabled=value;
    save.hidden=copy.hidden=fields.hidden;
    again.hidden=!current?.source_id;
    q('manual-close').disabled=value&&!fields.hidden;
  }
  async function generate(){
    if(pending)return;
    const version=++generation;
    busy(true);
    status.textContent='Модель готовит черновик по сохранённому автотесту…';
    try{
      const data=await api('/api/manual/generate/'+current.source_id,'POST');
      if(!dialog.open||version!==generation)return;
      show({...data,id:current.id});
      status.textContent='Черновик ИИ. Проверь примеры данных и результаты с пометкой «Уточнить». Изменения ещё не сохранены.';
    }catch(error){
      if(version===generation)status.textContent=error.message;
    }finally{if(version===generation)busy(false);}
  }
  function open(entry,auto=false){
    generation++;
    const name=entry.source_name||sourceItems.find(x=>x.id===entry.source_id)?.name||cases.find(x=>x.id===entry.source_id)?.name;
    q('manual-origin').textContent=name?'Автотест · '+name:'Без связи с автотестом';
    show(entry);
    fields.hidden=auto;
    busy(false);
    dialog.showModal();
    if(auto)generate();
  }
  function fromTest(id,existing){
    if(existing)open(existing);
    else open({source_id:id,steps:[],name:'',before:'',after:''},true);
  }
  shortcut.onclick=work(async()=>{
    const id=active;
    if(editorManual===undefined)await loadShortcut(id);
    if(editor.open&&active===id&&editorManual!==undefined)fromTest(id,editorManual);
  });
  q('manual-generate').onclick=()=>fromTest(source.value,linked(source.value));
  const blank=()=>({action:'',data:'',expected:''});
  q('manual-new').onclick=()=>open({name:'',before:'',after:'',steps:[blank()],source_id:null,revision:null});
  form.oninput=()=>{dirty=true;};
  again.onclick=()=>{
    if(dirty){status.textContent='Сохрани правки или закрой тест без сохранения перед новой генерацией.';return;}
    generate();
  };
  q('manual-add').onclick=()=>{
    current.steps.push(blank());dirty=true;rows();
    q('manual-steps').lastChild.querySelector('textarea').focus();
  };
  q('manual-close').onclick=()=>dialog.close();
  dialog.oncancel=e=>{if(pending&&!fields.hidden)e.preventDefault();};
  dialog.onclose=()=>{if(!dialog.open){generation++;current=null;pending=false;}};
  copy.onclick=async()=>{
    const lines=[Object.values(columns),...current.steps.map(s=>Object.keys(columns).map(k=>s[k]||'—'))];
    const cell=value=>value.replace(/[\t\r\n]+/g,' ').replace(/^\s*[=+@-]/,"'$&");
    try{
      await navigator.clipboard.writeText(lines.map(row=>row.map(cell).join('\t')).join('\n'));
      status.textContent='Таблица скопирована.';
    }catch{status.textContent='Нет доступа к буферу обмена. Разреши копирование в браузере.';}
  };
  form.onsubmit=async event=>{
    event.preventDefault();
    if(pending||fields.hidden)return;
    const {id,source_id,revision,steps}=current;
    const data={source_id,revision,steps};
    for(const key of ['name','before','after'])data[key]=q('manual-'+key).value.trim();
    if(!data.name||steps.some(step=>!step.action.trim())){
      status.textContent='Укажи название и действие для каждого шага.';return;
    }
    busy(true);
    try{
      await api('/api/manual'+(id?'/'+id:''),id?'PUT':'POST',data);
      dialog.close();
      if(editor.open&&active===source_id)await loadShortcut(active);
      else await load();
      notice('Ручной тест сохранён в разделе «Ручные тесты».');
    }catch(error){if(dialog.open)status.textContent=error.message;else notice(error.message,true);}
    finally{busy(false);}
  };
  return {load,reset,editorButton,loadShortcut};
}
