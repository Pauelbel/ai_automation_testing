'use strict';

function settingsCard({symbol,title,detail,target,edit,remove,primary=false}){
  const card=el('li'), heading=el('div',null,'card-title'), actions=el('div',null,'row case-row-actions');
  symbol.setAttribute('aria-hidden','true');
  heading.append(el('strong',title));
  if(primary)heading.append(el('span','Основной','stand-primary'));
  const change=iconButton('Изменить '+target,pencilPath,edit,'subtle');
  const drop=iconButton('Удалить '+target,binPath,remove,'subtle');
  drop.setAttribute('aria-haspopup','dialog');
  drop.setAttribute('aria-describedby',detail.id);
  actions.append(change,drop);
  card.append(symbol,heading,detail,actions);
  return {card,drop};
}

function setupStands(){
  const root=q('project-config'), form=q('stand-form'), list=q('stand-list');
  const add=q('add-stand-url'), cancel=q('stand-cancel'), name=q('stand-name'), url=q('stand-url');
  const globe='M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M2 12h20M12 2c-5.5 5.5-5.5 14.5 0 20 5.5-5.5 5.5-14.5 0-20Z';
  let items=[], editing=-1, session=0;
  function reset(){
    session++;
    items=[];editing=-1;root.inert=false;
    form.reset();form.hidden=add.hidden=true;
    list.replaceChildren();
  }
  function editor(index){
    editing=index;
    form.hidden=index<0;add.hidden=!form.hidden;
    cancel.hidden=!items.length;
    q('stand-name-title').textContent=index===0?'Название основного стенда':'Название дополнительного стенда';
    q('stand-url-title').textContent=index===0?'Основной URL стенда':'Дополнительный URL';
    name.value=items[index]?.name||'';
    url.value=items[index]?.url||'';
    url.setCustomValidity('');
    for(const [i,card] of Array.from(list.children).entries()){
      card.toggleAttribute('data-editing',i===index);
      for(const button of card.querySelectorAll('button'))button.disabled=!form.hidden;
    }
  }
  function confirmRemove(index){
    const item=items[index], next=items[1];
    let description='Адреса в сохранённых тестах не изменятся.';
    if(index===0)description=(next?'Основным станет стенд «'+(next.name||next.url)+'». ':
      'Это последний адрес стенда в проекте. ')+description;
    openAction({
      heading:'Удалить стенд «'+(item.name||item.url)+'»?',description,danger:true,
      run:()=>save(items.filter(stand=>stand!==item),'Адрес стенда удалён.')
    });
  }
  function row(item,index){
    const named=item.name&&item.name!==item.url;
    const title=named?item.name:index===0?'Основной стенд':'Дополнительный стенд';
    const detail=el('small',item.url);
    detail.id='stand-address-'+index;
    const {card}=settingsCard({
      symbol:pathIcon(globe),title,detail,primary:index===0&&named,
      target:'стенд «'+(item.name||item.url)+'»',
      edit:()=>{editor(index);name.focus();},remove:()=>confirmRemove(index)
    });
    return card;
  }
  function show(data){
    items=[data.url,...(data.additional_urls||[])].filter(Boolean).map(url=>({url,name:data.url_names?.[url]||''}));
    list.replaceChildren(...items.map(row));
    editor(items.length?-1:0);
    updateRecorderEntry();
  }
  async function save(next,message){
    if(root.inert)return;
    const current=session;
    root.inert=true;
    try{
      const data=await api('/api/project/config','PUT',{
        url:next[0]?.url||'',additional_urls:next.slice(1).map(item=>item.url),
        url_names:Object.fromEntries(next.filter(item=>item.name).map(item=>[item.url,item.name]))
      });
      if(current!==session)return;
      show(data);
      if(!q('variables').hidden)notice(message);
    }finally{
      if(current===session)root.inert=false;
    }
  }
  add.onclick=()=>{editor(items.length);name.focus();};
  cancel.onclick=()=>{
    const origin=list.children[editing]?.querySelector('button')||add;
    editor(-1);origin.focus();
  };
  url.oninput=()=>url.setCustomValidity('');
  form.addEventListener('submit',work(async()=>{
    if(form.hidden)return;
    const item={url:url.value.trim(),name:name.value.trim()};
    if(items.some((other,i)=>i!==editing&&other.url===item.url)){
      url.setCustomValidity('Этот URL уже указан в проекте.');url.reportValidity();return;
    }
    const next=items.slice();
    next[editing]=item;
    await save(next,'Адреса стендов сохранены.');
  }));
  return {reset,show,get items(){return items;},get primary(){return items[0]?.url;}};
}

function setupVariables(){
  const root=q('variables'), endpoint='/api/variables';
  let entries=[], editing=null, session=0, read=0, saving=false;
  const plurals=new Intl.PluralRules('ru');
  function count(n){
    return n+' '+({one:'сценарий',few:'сценария',many:'сценариев'})[plurals.select(n)];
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
    const used=el('small',item.usage_count?count(item.usage_count):'Не используется');
    used.id='variable-count-'+item.id;
    const {card,drop}=settingsCard({
      symbol:el('span','{x}','variable-symbol'),title:item.name,detail:used,target:'переменную «'+item.name+'»',
      edit:()=>{edit(item);name.focus();},remove:()=>remove(item)
    });
    card.dataset.variableId=item.id;
    drop.disabled=item.usage_count>0;
    if(drop.disabled)drop.title='Сначала убери переменную из связанных шагов.';
    return card;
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
