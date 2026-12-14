'use strict';
function setupManual(){
  const toggle=q('editor-switch'), auto=q('case-auto'), manual=q('case-manual');
  const form=q('manual-form'), fields=q('manual-fields'), status=q('manual-status');
  const again=q('manual-again'), copy=q('manual-copy'), save=q('manual-save');
  const columns={action:'Действие',data:'Тестовые данные',expected:'Ожидаемый результат'};
  let current=null, pending='', version=0, dirty=false, generated=false;

  function switchView(isManual){
    auto.setAttribute('aria-pressed',String(!isManual));
    manual.setAttribute('aria-pressed',String(isManual));
    q('edit-case').hidden=isManual;
    form.hidden=!isManual;
  }
  function reset(entry){
    version++;
    current=null;pending='';dirty=generated=false;
    toggle.hidden=entry?.role!=='test'||!entry.id;
    switchView(false);
    fields.hidden=again.hidden=copy.hidden=save.hidden=true;
    form.reset();q('manual-steps').replaceChildren();
    status.textContent='';
    q('manual-origin').textContent=toggle.hidden?'':'Автотест · '+entry.name;
  }
  editor.addEventListener('close',()=>{if(!editor.open)reset();});
  function changed(){
    dirty=true;status.textContent='';
  }
  function update(){
    const busy=Boolean(pending);
    fields.inert=busy;
    again.disabled=copy.disabled=save.disabled=busy;
    save.hidden=copy.hidden=fields.hidden;
    again.hidden=pending==='load';
    again.classList.toggle('subtle',!fields.hidden);
    again.textContent=!current?'Повторить загрузку':fields.hidden?'Создать ручной тест':'Сгенерировать заново';
    updateEditorControls();
  }
  async function request(kind){
    if(pending||toggle.hidden)return;
    const session=version, id=active;
    const valid=()=>session===version&&editor.open&&active===id;
    pending=kind;
    update();
    try{
      if(kind==='save'){
        const {id:key,source_id,revision,steps}=current;
        const data={source_id,revision,steps};
        for(const key of ['name','before','after'])data[key]=q('manual-'+key).value.trim();
        if(!data.name||steps.some(step=>!step.action.trim()))throw Error('Укажи название и действие для каждого шага.');
        const result=await api('/api/manual'+(key?'/'+key:''),key?'PUT':'POST',data);
        if(!valid())return;
        current={...data,id:result.id};
        dirty=generated=false;
        status.textContent='Ручной тест сохранён.';
        return;
      }
      const generate=kind==='generate';
      status.textContent=generate?'Модель готовит черновик по сохранённому автотесту…':'Открываю ручной тест-кейс…';
      const entry=generate?await api('/api/manual/generate/'+id,'POST'):await api('/api/manual/by-source/'+id);
      if(!valid())return;
      if(!entry){
        current={source_id:id};
        status.textContent='Ручного тест-кейса пока нет. ИИ создаст черновик по последней сохранённой версии автотеста.';
        return;
      }
      current=generate?{...entry,id:current.id}:entry;
      dirty=false;generated=generate;
      for(const key of ['name','before','after'])q('manual-'+key).value=current[key];
      rows();fields.hidden=false;
      status.textContent=generate?'Черновик ИИ. Проверь шаги и ожидаемые результаты перед сохранением.':
        entry.stale?'Автотест изменён. Проверь актуальность шагов.':'';
    }catch(error){
      if(valid())status.textContent=error.message;
    }finally{
      if(valid()){
        pending='';
        update();
        form.querySelector('.editor-body').scrollTop=0;
      }
    }
  }
  auto.onclick=()=>switchView(false);
  manual.onclick=()=>{
    switchView(true);
    if(!current)request('load');
  };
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
        current.steps.splice(i,1);changed();rows();
        list.querySelectorAll('textarea[required]')[Math.min(i,current.steps.length-1)].focus();
      },'subtle');
      remove.disabled=current.steps.length===1;
      row.append(remove);list.append(row);
    });
    q('manual-add').disabled=current.steps.length>=150;
  }
  form.oninput=changed;
  again.onclick=()=>{
    if(dirty){status.textContent='Сохрани правки перед новой генерацией.';return;}
    request(current?'generate':'load');
  };
  q('manual-add').onclick=()=>{
    current.steps.push({action:'',data:'',expected:''});changed();rows();
    q('manual-steps').lastChild.querySelector('textarea').focus();
  };
  copy.onclick=async()=>{
    const lines=[Object.values(columns),...current.steps.map(s=>Object.keys(columns).map(k=>s[k]||'—'))];
    const cell=value=>value.replace(/[\t\r\n]+/g,' ').replace(/^\s*[=+@-]/,"'$&");
    try{
      await navigator.clipboard.writeText(lines.map(row=>row.map(cell).join('\t')).join('\n'));
      status.textContent='Таблица скопирована.';
    }catch{status.textContent='Нет доступа к буферу обмена. Разреши копирование в браузере.';}
  };
  form.onsubmit=event=>{
    event.preventDefault();
    if(!form.hidden&&!fields.hidden)request('save');
  };
  return {
    reset, saving:()=>pending==='save', hasDraft:()=>dirty,
    beforeAutoSave(){
      if(pending==='generate')throw Error('Дождись генерации ручного тест-кейса.');
      if(generated&&dirty)throw Error('Сначала сохрани правки в черновике ручного тест-кейса. После изменения автотеста понадобится новый черновик.');
    }
  };
}
