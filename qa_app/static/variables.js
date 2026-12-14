'use strict';

function setupVariables(){
  const root=q('variables'), endpoint='/api/variables';
  let entries=[], editing=null, session=0, read=0, saving=false;
  const plurals=new Intl.PluralRules('ru');
  function count(n){
    return n+' '+({one:'сценарий',few:'сценария',many:'сценариев'})[plurals.select(n)];
  }
  function control(text,run){
    const button=el('button',text,'subtle');
    button.type='button';
    button.addEventListener('click',work(run));
    return button;
  }

  const form=q('variable-form'), heading=q('variable-heading'), usage=q('variable-usage');
  const name=q('variable-name'), value=q('variable-value'), valueTitle=q('variable-value-title');
  const save=q('variable-save'), cancel=q('variable-cancel'), list=q('variable-list');
  const status=q('variable-status'), retry=q('variable-retry');
  cancel.onclick=()=>{edit();name.focus();};
  retry.onclick=load;
  function describe(item){
    if(!item){
      usage.textContent='После сохранения значение будет скрыто.';
      return;
    }
    const effect=item.usage_count
      ?'Новое значение получат только связанные шаги ('+count(item.usage_count)+').'
      :'Переменная пока не используется.';
    usage.textContent=effect+' Оставь поле пустым, чтобы сохранить прежнее значение.';
  }
  function edit(item){
    editing=item?.id??null;
    name.value=item?.name??'';name.setCustomValidity('');
    value.value='';value.required=!item;
    heading.textContent=item?'Изменить «'+item.name+'»':'Переменные проекта';
    valueTitle.textContent=item?'Новое значение':'Значение';
    save.textContent=item?'Сохранить':'Добавить';
    cancel.hidden=!item;
    describe(item);
  }
  function remove(item){
    const current=session;
    openAction({
      heading:'Удалить переменную «'+item.name+'»?',danger:true,
      description:'Сохранённое значение будет удалено без возможности восстановления.',
      run:()=>{if(current===session)return write('DELETE',item.id);}
    });
  }
  function row(item){
    const li=el('li'), info=el('div'), actions=el('div',null,'row');
    li.dataset.variableId=item.id;
    const caption=el('strong',item.name), used=el('small',count(item.usage_count));
    caption.id='variable-caption-'+item.id;used.id='variable-count-'+item.id;
    info.append(caption,used);
    const change=control('Изменить',()=>{edit(item);name.focus();});
    change.setAttribute('aria-describedby',caption.id);
    const drop=control('Удалить',()=>remove(item));
    drop.disabled=item.usage_count>0;
    drop.setAttribute('aria-haspopup','dialog');
    drop.setAttribute('aria-describedby',caption.id+' '+used.id);
    if(drop.disabled)drop.title='Сначала убери переменную из связанных шагов.';
    actions.append(change,drop);
    li.append(info,actions);
    return li;
  }
  async function load(){
    const request=++read;
    list.setAttribute('aria-busy','true');
    status.classList.remove('bad');retry.hidden=true;
    status.textContent=entries.length?'':'Загружаю переменные…';
    try{
      const data=await api(endpoint);
      if(request!==read)return;
      entries=data;
      list.replaceChildren(...entries.map(row));
      status.textContent=entries.length?'Удалить можно только переменные, которые не используются в тестах.':'В проекте пока нет переменных.';
      if(editing){
        const item=entries.find(entry=>entry.id===editing);
        if(item)describe(item);
        else edit();
      }
    }catch(error){
      if(request!==read||error.name==='AbortError')return;
      status.classList.add('bad');status.textContent='Не удалось загрузить переменные. '+error.message;
      retry.hidden=false;
    }finally{
      if(request===read)list.removeAttribute('aria-busy');
    }
  }
  function busy(flag){
    saving=flag;
    form.inert=list.inert=save.disabled=flag;
  }
  async function write(method,id,data){
    if(saving)return;
    const current=session;
    busy(true);
    try{
      await api(id?endpoint+'/'+id:endpoint,method,data);
      if(current!==session)return;
      if(method!=='DELETE'||editing===id)edit();
      await load();
      if(current===session&&!root.hidden)notice(method==='DELETE'?'Переменная удалена.':'Переменная сохранена.');
    }catch(error){
      if(current===session)throw error;
    }finally{
      if(current===session)busy(false);
    }
    if(current===session&&method!=='DELETE'&&!root.hidden)name.focus();
  }
  name.addEventListener('input',()=>name.setCustomValidity(''));
  form.addEventListener('submit',work(async()=>{
    const data={name:name.value.trim()};
    if(!data.name){
      name.setCustomValidity('Введи название переменной.');name.reportValidity();return;
    }
    if(value.value)data.value=value.value;
    await write(editing?'PUT':'POST',editing,data);
  }));
  function reset(){
    session++;read++;
    entries=[];list.replaceChildren();list.removeAttribute('aria-busy');
    status.textContent='';retry.hidden=true;
    busy(false);edit();
  }
  reset();
  return {reset,load,items:()=>entries};
}
