'use strict';
const q = (name) => document.getElementById(name);
const el = (tag, text, cls) => {const node=document.createElement(tag); if(text!=null) node.textContent=text; if(cls) node.className=cls; return node;};
const demoUrl = location.origin + '/demo';
const actions = {goto:'Открыть страницу', click:'Нажать', fill:'Заполнить', press:'Нажать клавишу', check:'Отметить', uncheck:'Снять отметку', select_option:'Выбрать вариант', visible:'Проверить видимость', has_text:'Проверить текст', nonempty_text:'Проверить, что текст не пуст', has_value:'Проверить значение', is_checked:'Проверить, что отмечено', is_unchecked:'Проверить, что не отмечено', link_destination:'Проверить адрес перехода', has_url:'Проверить адрес страницы'};
const locatorKinds = {role:'Роль',text:'Текст',label:'Подпись',placeholder:'Подсказка',test_id:'Test ID',title:'Title',alt:'Alt',css:'CSS'};
actions.switch_to_popup='Перейти в новую вкладку';
actions.return_to_opener='Вернуться в исходную вкладку';
const tabActions=new Set(['switch_to_popup','return_to_opener']);
const needsValue = new Set(['goto','fill','press','select_option','has_text','has_value','link_destination','has_url']);
let cases=[], runs=[], steps=[], active=null, polling=null, selected=new Set();
let repairTarget=null, candidate=null, launching=false;
const expandedRuns = new Set();
let recordingState="idle", recordingWorkflow=null, stopping=false, editorBusy=false;
const editor=q('editor');
editor.dataset.mode='case';
let project=null, projects=[], projectLoading=null;
let folders=[], folderView='all', casePage=1, caseTotal=0, caseRead=0;
let caseCounts={}, draggedFolder=null;
let folderPaths=new Map(), lastStatuses={}, liveStatuses={}, progressTimer, progressRead=0;
const openFolders=new Set();
const pageSize=50;
const settingsTabs=new Set([...document.querySelectorAll('.settings-tabs a')].map(link=>link.hash.slice(1)));
const projectSettingsKey="qa-active-project";
const manuals=setupManual();
const projectVariables=setupVariables();
const projectStands=setupStands();
const currentProject = () => projects.find(item=>item.id===project);
const artifact = path => path+"?project="+encodeURIComponent(project);
let recorderStarting=false, liveSteps=[], liveSignature='';
let recordingName='', recordingUrl='', recordingDraft=null, saveAfterStop=false, recordingRead=0;
let draftWarning='', recordingRetry=false;
let guidedCase=null, guidedState=null;
let recordBefore=[], recordWithConditions=false, recordGroup=null, openAfterSetup=false;
const liveEdits=new Map(), liveDeleted=new Map();

function setupSidebarResize(){
  const handle=q('sidebar-resizer'), sidebar=q('sidebar');
  const key='qa-sidebar-width', min=170;
  let preferred=Number(localStorage.getItem(key)) || null;
  let max, drag=null;
  const clamp=width=>Math.max(min,Math.min(max,Math.round(width)));
  function render(){
    if(preferred===null)document.body.style.removeProperty('--sidebar-width');
    else document.body.style.setProperty('--sidebar-width',clamp(preferred)+'px');
    const width=preferred===null ? sidebar.offsetWidth : clamp(preferred);
    handle.setAttribute('aria-valuenow',width);
    handle.setAttribute('aria-valuetext',width+' пикс.');
  }
  function resize(){
    max=Math.max(min,Math.min(420,document.documentElement.clientWidth-480));
    handle.setAttribute('aria-valuemax',max);
    render();
  }
  function save(){
    if(preferred===null)localStorage.removeItem(key);
    else localStorage.setItem(key,preferred);
  }
  handle.setAttribute('aria-valuemin',min);
  window.addEventListener('resize',resize);
  resize();
  handle.addEventListener('pointerdown',event=>{
    if(event.button!==0 || !event.isPrimary || drag)return;
    // A draggable test row can slide under the initial press as the menu narrows.
    event.preventDefault();
    drag={id:event.pointerId,x:event.clientX,width:sidebar.offsetWidth,previous:preferred};
    handle.setPointerCapture(event.pointerId);
    document.body.classList.add('resizing-sidebar');
  });
  handle.addEventListener('pointermove',event=>{
    if(drag?.id!==event.pointerId)return;
    preferred=clamp(drag.width+event.clientX-drag.x);
    render();
  });
  handle.addEventListener('pointercancel',event=>{
    if(drag?.id!==event.pointerId)return;
    preferred=drag.previous;
    render();
  });
  handle.addEventListener('lostpointercapture',event=>{
    if(drag?.id!==event.pointerId)return;
    drag=null;
    document.body.classList.remove('resizing-sidebar');
    save();
  });
  handle.addEventListener('dblclick',()=>{
    preferred=null;
    render();
    save();
  });
  handle.addEventListener('keydown',event=>{
    const width=sidebar.offsetWidth;
    const sizes={ArrowLeft:width-10,ArrowRight:width+10,Home:min,End:max};
    if(!Object.hasOwn(sizes,event.key))return;
    event.preventDefault();
    preferred=clamp(sizes[event.key]);
    render();
    save();
  });
}
setupSidebarResize();

async function api(url, method='GET', body, signal){
  const requestedProject=project;
  const catalog=url.startsWith('/api/projects');
  const headers=new Headers(body===undefined?{}:{'Content-Type':'application/json'});
  if(!catalog&&requestedProject)headers.set('X-QA-Project',requestedProject);
  const res = await fetch(url,{method,headers,signal,body:body===undefined?undefined:JSON.stringify(body)});
  const data = res.ok&&res.headers.get('content-type')==='application/zip'?await res.blob():await res.json();
  if(!catalog&&requestedProject!==project)throw new DOMException('Проект переключён.','AbortError');
  if (!res.ok){
    const error=Error(typeof data.detail==='string'?data.detail:'Не удалось выполнить действие.');
    error.status=res.status;
    throw error;
  }
  return data;
}
function notice(text, bad=false){
  if(editor.open){
    const message=q('editor-notice');
    message.hidden=!text;message.textContent=text||'';message.className=bad?'bad':'';
    return;
  }
  q('notice').hidden=!text;
  q('notice').textContent=text || '';
  q('notice').className=bad?'bad':'';
}
function work(fn){return async (event)=>{event?.preventDefault();try{await fn();}catch(e){if(e.name!=='AbortError')notice(e.message || 'Ошибка.',true);}}}
function button(label, fn, cls='subtle'){const b=el('button',label,cls);b.type='button';b.addEventListener('click',work(fn));return b;}
const actionDialog=q('action-dialog');
let dialogTask=null, dialogOrigin=null, dialogBusy=false;
function openAction({heading,description,label,danger=false,run}) {
  dialogOrigin=document.activeElement;dialogTask={label,run};
  q('dialog-heading').textContent=heading;q('dialog-description').textContent=description;
  q('dialog-field').hidden=!label;
  const input=q('dialog-input');
  if(label)q('dialog-field').firstChild.textContent=label+' ';
  input.value='';input.required=Boolean(label);
  q('dialog-error').hidden=true;q('dialog-error').textContent='';
  const submit=q('dialog-submit');
  submit.textContent=danger?'Удалить':'Создать';submit.classList.toggle('danger',danger);
  actionDialog.showModal();
  (label?input:q('dialog-cancel')).focus();
}
function dialogError(message){
  q('dialog-error').textContent=message;q('dialog-error').hidden=false;
}
q('dialog-cancel').addEventListener('click',()=>{if(!dialogBusy)actionDialog.close();});
actionDialog.addEventListener('cancel',e=>{if(dialogBusy)e.preventDefault();});
actionDialog.addEventListener('close',()=>{
  if(actionDialog.open)return;
  dialogTask=null;
  if(dialogOrigin?.isConnected&&!dialogOrigin.closest('[hidden]'))dialogOrigin.focus();
  else q('workspace').focus({preventScroll:true});
  dialogOrigin=null;
});
q('action-form').addEventListener('submit',async e=>{
  e.preventDefault();
  if(!dialogTask||dialogBusy)return;
  const name=q('dialog-input').value.trim();
  if(dialogTask.label&&!name){dialogError('Введи название.');q('dialog-input').focus();return;}
  dialogBusy=true;q('dialog-submit').disabled=q('dialog-cancel').disabled=true;
  q('dialog-error').hidden=true;
  try {await dialogTask.run(name);actionDialog.close();}
  catch(err){dialogError(err.message||'Не удалось выполнить действие.');}
  finally{dialogBusy=false;q('dialog-submit').disabled=q('dialog-cancel').disabled=false;}
});
function option(value,label){const node=el('option',label);node.value=value;return node;}
function label(name, control){const l=el('label',name);l.append(control);return l;}
function wrappingField(){
  const x=el('textarea',null,'wrap-field');x.rows=1;
  return x;
}
function field(value,onChange,attrs={},control=el('input')){
  const x=control; x.value=value??'';
  Object.assign(x,attrs); x.addEventListener('input',()=>onChange(x.value));
  return x;
}
function selectField(values, value, change){
  const x=el('select'); Object.entries(values).forEach(([k,v])=>x.append(option(k,v)));
  x.value=value; x.addEventListener('change',()=>change(x.value)); return x;
}
const binPath='M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 10v7m4-7v7';
const pencilPath='M12 20h9M4 20l4-.8L20 7l-4-4L4 15zM13 6l4 4';
const codePath='M7 6.5L1.5 12 7 17.5M17 6.5l5.5 5.5-5.5 5.5M14.5 3l-5 18';
const specialFolders={all:'Тесты проекта',unfiled:'В корне проекта'};
const closedFolderPath='M3 7V5h7l2 2h9v13H3V7z';
const openFolderPath='M3 19V5h7l2 2h9v4M3 19l3-8h16l-3 8H3z';
const addFolderPath='M3 7V5h7l2 2h9v13H3V7zm9 3v7m-3.5-3.5h7';
function folderLabel(id){
  return specialFolders[id]||folders.find(folder=>folder.id===id)?.name||'В корне проекта';
}
function namedFolder(){
  return Object.hasOwn(specialFolders,folderView)?null:folderView;
}
async function selectFolder(id){
  folderView=id;casePage=1;caseTotal=0;selected.clear();
  cases=cases.filter(item=>item.role!=='test');
  location.hash='tests';paintProjects();paintCases();
  await loadCases();
}
function newFolder(parent){
  openAction({heading:parent?'Новая подпапка':'Новая папка',
    description:parent?'В папке «'+folderLabel(parent)+'».':'В проекте «'+currentProject().name+'».',label:'Название папки',
    run:async name=>{
      const item=await api('/api/folders','POST',{name,parent_id:parent});
      if(parent)openFolders.add(parent);
      await loadFolders();await selectFolder(item.id);
    }});
}
async function moveToFolder(ids,folder){
  await api('/api/cases/move','POST',{tests:ids,folder});
  ids.forEach(id=>selected.delete(id));
  await loadCases();notice('Перемещено тестов: '+ids.length+'. Папка: '+folderLabel(folder||'unfiled')+'.');
}
function folderButton(id){
  const b=button(folderLabel(id),async()=>{
    await selectFolder(id);
    if(folderView===id)q('project-list').querySelector('[data-folder="'+id+'"]')?.focus({preventScroll:true});
  },'folder-link');
  b.dataset.folder=id;
  b.setAttribute('aria-pressed',String(folderView===id));
  b.addEventListener('dragover',event=>{
    if(draggedCase?.role!=='test')return;
    event.preventDefault();event.dataTransfer.dropEffect='move';b.classList.add('drop-target');
  });
  b.addEventListener('dragleave',()=>b.classList.remove('drop-target'));
  b.addEventListener('drop',event=>{
    if(draggedCase?.role!=='test')return;
    event.preventDefault();const entry=draggedCase;endDrag();
    work(()=>moveToFolder([entry.id],id))();
  });
  return b;
}

function folderDropTarget(row, projectId, placement){
  function target(event){
    if(!draggedFolder||draggedFolder.project!==projectId||project!==projectId)return null;
    const destination=placement(event,draggedFolder.id);
    if(!destination||destination.target===draggedFolder.id)return null;
    const byId=new Map(folders.map(item=>[item.id,item]));
    for(let parent=destination.parent;parent;parent=byId.get(parent)?.parent_id){
      if(parent===draggedFolder.id)return null;
    }
    return destination;
  }
  row.addEventListener('dragover',event=>{
    if(!draggedFolder)return;
    delete row.dataset.folderDrop;
    const destination=target(event);
    if(!destination)return;
    event.preventDefault();event.dataTransfer.dropEffect='move';
    row.dataset.folderDrop=destination.edge;
  });
  row.addEventListener('dragleave',event=>{
    if(!row.contains(event.relatedTarget))delete row.dataset.folderDrop;
  });
  row.addEventListener('drop',event=>{
    const destination=target(event);
    if(!destination)return;
    event.preventDefault();const {id}=draggedFolder;finishFolderDrag();
    work(async()=>{
      await api('/api/folders/'+id,'PATCH',{parent_id:destination.parent,before_id:destination.before});
      if(destination.parent)openFolders.add(destination.parent);
      await loadFolders();notice('Папка перемещена.');
    })();
  });
}
function finishFolderDrag(){
  draggedFolder=null;
  q('project-list').querySelectorAll('[data-folder-drop]').forEach(row=>delete row.dataset.folderDrop);
}
function confirmDeleteFolder(id){
  openAction({heading:'Удалить папку «'+folderLabel(id)+'»?',danger:true,
    description:'Тесты останутся в проекте, а подпапки поднимутся на один уровень.',
    run:async()=>{
      await api('/api/folders/'+id,'DELETE');
      openFolders.delete(id);await loadFolders();
      if(folderView===id)await selectFolder('all');
      else await loadCases();
    }});
}
function folderTree(){
  const children=new Map();
  for(const folder of folders){
    if(!children.has(folder.parent_id))children.set(folder.parent_id,[]);
    children.get(folder.parent_id).push(folder);
  }
  function branch(parent){
    const list=el('ul');
    const siblings=children.get(parent)||[];
    for(const [index,item] of siblings.entries()){
      const li=el('li'), row=el('div',null,'folder-row');
      const expanded=openFolders.has(item.id);
      const icon=iconButton('Подпапки «'+item.name+'»',expanded?openFolderPath:closedFolderPath,()=>{
        expanded?openFolders.delete(item.id):openFolders.add(item.id);paintProjects();
        q('project-list').querySelector('[data-toggle-folder="'+item.id+'"]')?.focus({preventScroll:true});
      },'folder-toggle');
      icon.dataset.toggleFolder=item.id;
      if(children.has(item.id))icon.setAttribute('aria-expanded',String(expanded));
      else{icon.disabled=true;icon.setAttribute('aria-hidden','true');}
      const name=folderButton(item.id);
      name.draggable=true;
      name.addEventListener('dragstart',event=>{
        draggedFolder={id:item.id,project};
        event.dataTransfer.setData('text/plain',item.id);event.dataTransfer.effectAllowed='move';
      });
      name.addEventListener('dragend',finishFolderDrag);
      folderDropTarget(row,project,(event,source)=>{
        const bounds=row.getBoundingClientRect(), offset=(event.clientY-bounds.top)/bounds.height;
        if(offset<0.25)return {edge:'before',parent,target:item.id,before:item.id};
        if(offset>0.75)return {edge:'after',parent,target:item.id,before:siblings.slice(index+1).find(x=>x.id!==source)?.id??null};
        return {edge:'into',parent:item.id,target:item.id,before:null};
      });
      const add=iconButton('Создать подпапку',addFolderPath,()=>newFolder(item.id),'tree-action');
      const remove=iconButton('Удалить папку «'+item.name+'»',binPath,()=>confirmDeleteFolder(item.id),'tree-action tree-remove');
      add.setAttribute('aria-haspopup','dialog');remove.setAttribute('aria-haspopup','dialog');
      row.append(icon,name,add,remove);li.append(row);
      if(expanded&&children.has(item.id))li.append(branch(item.id));
      list.append(li);
    }
    return list;
  }
  const view=el('div',null,'folder-tree');
  view.append(branch(null));return view;
}
async function loadFolders(){
  const requested=project;
  const response=await api('/api/folders');
  if(project!==requested)return;
  folders=response;
  const byId=new Map(folders.map(folder=>[folder.id,folder]));
  folderPaths=new Map(folders.map(folder=>{
    const names=[folder.name];
    for(let parent=byId.get(folder.parent_id);parent;parent=byId.get(parent.parent_id))names.unshift(parent.name);
    return [folder.id,names.join(' / ')];
  }));
  paintProjects();paintCaseFolders();
}
function pageControls(root,page,total,go){
  const pages=Math.max(1,Math.ceil(total/pageSize));root.replaceChildren();root.hidden=pages<=1;
  if(root.hidden)return;
  async function changePage(delta){
    await go(page+delta);
    const again=root.querySelector(delta>0?'.page-next':'.page-back');
    (again&&!again.disabled?again:root.querySelector('.page-back:enabled,.page-next:enabled'))?.focus({preventScroll:true});
  }
  const back=button('Назад',()=>changePage(-1)), next=button('Далее',()=>changePage(1));
  back.classList.add('page-back');next.classList.add('page-next');
  back.disabled=page<=1;next.disabled=page>=pages;
  const form=el('form',null,'row page-jump'), number=el('input'), jump=el('button','Перейти','subtle');
  number.type='number';number.min='1';number.max=String(pages);number.value=String(page);number.required=true;
  const pageLabel=label('Страница',number);pageLabel.className='inline';
  form.append(pageLabel,el('span','из '+pages),jump);
  form.addEventListener('submit',async event=>{
    event.preventDefault();
    if(number.valueAsNumber===page)return;
    try{await go(number.valueAsNumber);root.querySelector('input')?.focus({preventScroll:true});}
    catch(error){if(error.name!=='AbortError')notice(error.message,true);}
  });
  const range=el('span',((page-1)*pageSize+1)+'–'+Math.min(page*pageSize,total)+' из '+total+' тестов');
  range.setAttribute('aria-live','polite');root.append(back,next,form,range);
}
function paintProjects(){
  const list=q('project-list');list.replaceChildren();
  for(const item of projects){
    const b=button(item.name,async()=>{
      if(project===item.id)await selectFolder('all');
      else{
        location.hash='tests';
        await activateProject(item.id);
      }
      if(project===item.id&&location.hash==='#tests'){
        q('project-list').querySelector('[data-project="'+item.id+'"]')?.focus({preventScroll:true});
      }
    },'project-item');
    b.dataset.project=item.id;
    b.setAttribute('aria-pressed',String(project===item.id));b.title=item.name;
    const remove=iconButton('Удалить проект «'+item.name+'»',binPath,()=>confirmDeleteProject(item),'tree-action tree-remove');
    remove.disabled=projectLoading===item.id;
    remove.setAttribute('aria-haspopup','dialog');
    const row=el('div',null,'project-row');
    const add=iconButton('Создать папку',addFolderPath,async()=>{
      if(project!==item.id)await activateProject(item.id);
      if(project===item.id)newFolder(null);
    },'tree-action');
    add.setAttribute('aria-haspopup','dialog');
    row.append(b,add,remove);list.append(row);
    folderDropTarget(row,item.id,()=>({edge:'into',parent:null,before:null}));
    if(project===item.id)list.append(folderTree());
  }
}
async function activateProject(id){
  cancelDiscovery();q('ai-connection').reset();q('ai-provider').disabled=true;
  q('ai-saved').replaceChildren();
  projectLoading=project=id;cases=[];runs=[];selected.clear();expandedRuns.clear();
  clearTimeout(progressTimer);progressRead++;lastStatuses={};liveStatuses={};folderPaths.clear();
  folders=[];folderView='all';casePage=1;caseTotal=0;caseCounts={};caseRead++;openFolders.clear();
  q('folder-operation').close();moveDialog.close();
  manuals.reset();
  projectVariables.reset();
  repairTarget?.controller?.abort();
  repairTarget=null;candidate=null;active=null;notice('');
  if(polling){clearTimeout(polling);polling=null;}
  recordingRead++;recordingState='idle';recordingWorkflow=null;stopping=saveAfterStop=false;
  resetLive();q('guided-case').value='';recorderStarting=false;
  projectStands.reset();
  q('open-recorder').disabled=true;editor.dataset.mode='case';
  q('allure-template').disabled=q('save-report-settings').disabled=true;
  editor.close();
  q('run-list').replaceChildren();
  q('run-filter').value='all';paintCases();paintProjects();
  if(id)localStorage.setItem(projectSettingsKey,id);else localStorage.removeItem(projectSettingsKey);
  const initialView=paintTabs();
  if(id){
    try{
      await Promise.all([initialView,loadCases(),loadFolders(),loadProjectConfig(),recording()]);
      if(project===id){q('open-recorder').disabled=false;updateRecorderEntry();}
    }finally{
      if(project===id){
        projectLoading=null;
        const remove=q('project-list').querySelector('[data-project="'+id+'"] ~ .tree-remove');
        if(remove)remove.disabled=false;
      }
    }
  }
}
async function loadProjects(preferred=project){
  projects=await api('/api/projects');
  await activateProject(projects.find(p=>p.id===preferred)?.id??projects[0]?.id??null);
}
q('new-project').addEventListener('click',()=>openAction({
  heading:'Новый проект',description:'У проекта будут свои параметры, тесты и результаты.',label:'Название проекта',
  run:async name=>{
    const item=await api('/api/projects','POST',{name});
    location.hash='variables';await loadProjects(item.id);notice('Проект создан.');
  }
}));
function confirmDeleteProject(item){
  openAction({heading:'Удалить проект «'+item.name+'»?',description:'Все тесты, настройки и результаты прогонов этого проекта будут удалены безвозвратно.',danger:true,
    run:async()=>{
      await api('/api/projects/'+item.id,'DELETE');
      if(project===item.id)await loadProjects();
      else{
        projects=projects.filter(p=>p.id!==item.id);
        paintProjects();
      }
      notice('Проект удалён.');
    }
  });
}
function paintTabs(){
  let target=location.hash.slice(1);
  if(target==='manual'){target='tests';history.replaceState(history.state,'','#tests');}
  if(target==='project-main'){target='variables';history.replaceState(history.state,'','#variables');}
  if(!settingsTabs.has(target)&&!['tests','runs'].includes(target))target='tests';
  if(target!=='tests'&&editor.open){liveStepDialog.close();editor.close();}
  const item=currentProject();
  const settings=settingsTabs.has(target);
  const projectTab=settings?'settings':target;
  q('project-top').hidden=!item;
  q('project-settings').hidden=!item||!settings;
  q('recorder-entry').hidden=target!=='tests';
  q('empty-workspace').hidden=Boolean(item);
  document.querySelectorAll('.view').forEach(x=>x.hidden=!item||x.id!==target);
  for(const link of document.querySelectorAll('.project-tabs a')){
    const selected=link.dataset.tab?link.dataset.tab===projectTab:link.hash==='#'+target;
    if(selected)link.setAttribute('aria-current','page');
    else link.removeAttribute('aria-current');
  }
  q('crumb').textContent=item?.name??'Проекты';
  if(!item)return;
  if(target==='ollama')return work(loadConnection)();
  cancelDiscovery();q('ai-key').value='';
  if(target==='tests')return Promise.all([work(refreshProgress)(),work(refreshStepVariables)()]);
  if(target==='runs')return work(loadRuns)();
  if(target==='prompts')return work(loadPrompts)();
  if(target==='browsers')return work(loadBrowserSettings)();
  if(target==='variables')return work(projectVariables.load)();
}
window.addEventListener('hashchange',paintTabs);
const downloadTests=q('export-tests');
function updateExport(){
  const count=caseCounts.test||0;
  q('export-count').textContent=count?'Автотестов в проекте: '+count:'В проекте пока нет автотестов';
  downloadTests.disabled=!count||downloadTests.hasAttribute('aria-busy');
}
downloadTests.addEventListener('click',work(async()=>{
  downloadTests.setAttribute('aria-busy','true');
  downloadTests.textContent='Собираю архив…';
  updateExport();notice('');
  try{
    const archive=await api('/api/export/tests.zip');
    const link=document.createElement('a');
    link.href=URL.createObjectURL(archive);
    link.download='playwright-tests.zip';
    link.click();
    setTimeout(()=>URL.revokeObjectURL(link.href),30000);
  }finally{
    downloadTests.removeAttribute('aria-busy');
    downloadTests.textContent='Скачать ZIP';
    updateExport();
  }
}));
q('workspace').addEventListener('click',event=>{
  const current=event.target.closest('.project-tabs a[aria-current="page"]');
  if(!current||event.button!==0||event.ctrlKey||event.metaKey||event.shiftKey||event.altKey)return;
  // Following the current fragment again scrolls past the navigation to its section.
  event.preventDefault();
  if(current.dataset.tab==='tests'&&location.hash!==current.hash)history.replaceState(history.state,'',current.href);
});
document.querySelector('.skip').addEventListener('click',event=>{
  event.preventDefault();
  q('workspace').focus();
});

function table(columns, name){
  const wrap=el('div',null,'table-wrap');
  const grid=el('table'); grid.setAttribute('aria-label',name);
  const thead=grid.createTHead(), row=thead.insertRow();
  for(const column of columns){const th=el('th');th.scope='col';
    if(typeof column==='string')th.textContent=column;else th.append(column);row.append(th);}
  const body=grid.createTBody(); wrap.append(grid);return {wrap,body};
}
function boxCheck(labelText){
  const check=el('input');check.type='checkbox';check.setAttribute('aria-label',labelText);return check;
}
function selections(){
  q('bulk-actions').hidden=!selected.size;
  q('selected-count').textContent='Выбрано: '+selected.size;
  q('run-selection-limit').hidden=selected.size<=20;
  const runBusy=launching||Object.keys(liveStatuses).length>0;
  q('start-run').disabled=runBusy||!selected.size||selected.size>20;
  q('clear-selection').disabled=launching;
  q('assign-selected').disabled=!cases.some(x=>x.role!=='test');
  q('run-folder').disabled=runBusy||!caseTotal;
  const all=q('select-visible');
  if(all){
    const choices=[...q('cases').querySelectorAll('tbody input[type=checkbox]')];
    all.checked=choices.length>0&&choices.every(x=>x.checked);
    all.indeterminate=!all.checked&&choices.some(x=>x.checked);
  }
}
function assignedIds(entry,role){
  return entry?.[role+'s']??(entry?.[role]?[entry[role]]:[]);
}
function effectiveConditions(entry,role){
  const pool=cases.filter(item=>item.role===role);
  const inherited=pool.filter(item=>item.scope==='all');
  const assigned=assignedIds(entry,role).map(id=>pool.find(item=>item.id===id)).filter(item=>item&&item.scope!=='all');
  return {inherited,assigned};
}
function conditionSummary(entry){
  const root=q('case-condition-summary');root.replaceChildren();root.hidden=entry?.role!=='test';
  if(root.hidden)return;
  root.append(el('h3','Условия теста'));
  for(const [role,title] of [['precondition','Предусловия'],['postcondition','Постусловия']]){
    const {inherited}=effectiveConditions(entry,role);
    const assigned=assignedIds(entry,role).map(id=>cases.find(item=>item.id===id)).filter(Boolean);
    const group=el('section',null,'condition-group');group.append(el('h4',title));
    const sources=el('div',null,'condition-sources');
    for(const [label,names] of [
      ['От проекта',inherited.map(x=>x.name)],
      ['Назначены тесту',assigned.map(x=>x.name+(x.scope==='all'?' (также от проекта)':''))]
    ]){
      const source=el('div');
      source.append(el('span',label+': ','condition-label'));
      if(names.length){
        const list=el('ul');
        for(const name of names)list.append(el('li',name));
        source.append(list);
      }else source.append(el('span','нет','condition-empty'));
      sources.append(source);
    }
    group.append(sources);
    root.append(group);
  }
  if(!root.querySelector('li')){
    root.replaceChildren(el('span','Предусловия и постусловия не назначены.','condition-empty'));
  }
}
let folderOperation=null;
function assignmentOptions(){
  const input=q('assign-condition'),remove=q('assign-mode').value==='remove',previous=input.value;
  input.replaceChildren();
  for(const [role,title] of [['precondition','Предусловия'],['postcondition','Постусловия']]){
    const group=el('optgroup');group.label=title;
    for(const item of cases.filter(x=>x.role===role&&(remove||x.scope!=='all'))){
      group.append(option(item.id,item.name+(item.scope==='all'?' · от проекта':'')));
    }
    if(group.children.length)input.append(group);
  }
  if([...input.options].some(x=>x.value===previous))input.value=previous;
  q('operation-submit').disabled=!input.options.length;
}
q('assign-mode').addEventListener('change',assignmentOptions);
function openOperation(kind,ids){
  if(!ids.length)return;
  folderOperation={kind,ids};
  const move=kind==='move';
  q('operation-heading').textContent=move?'Переместить в папку':'Условия выбранных тестов';
  q('operation-target').textContent='Выбрано тестов: '+ids.length;
  q('folder-destination-label').hidden=!move;q('assignment-fields').hidden=move;
  if(move){
    const paths=[...folderPaths].map(([key,path])=>option(key,path));
    q('folder-destination').replaceChildren(option('','В корень проекта'),...paths);
    const entry=ids.length===1&&cases.find(item=>item.id===ids[0]);
    if(entry){
      q('operation-target').textContent=entry.name;
      q('folder-destination').value=entry.group||'';
    }
  }else{
    q('assign-mode').value=cases.some(x=>x.role!=='test'&&x.scope!=='all')?'add':'remove';
    assignmentOptions();
  }
  q('operation-error').hidden=true;q('operation-submit').disabled=!move&&!q('assign-condition').options.length;
  q('folder-operation').showModal();
}
q('move-selected').addEventListener('click',()=>openOperation('move',[...selected]));
q('assign-selected').addEventListener('click',()=>openOperation('assign',[...selected]));
q('operation-cancel').addEventListener('click',()=>q('folder-operation').close());
q('operation-form').addEventListener('submit',async event=>{
  event.preventDefault();
  const {kind,ids}=folderOperation;
  const submit=q('operation-submit');submit.disabled=true;
  try{
    if(kind==='move')await moveToFolder(ids,q('folder-destination').value||null);
    else{
      await api('/api/conditions/'+q('assign-condition').value+'/assign','POST',{tests:ids,assigned:q('assign-mode').value==='add'});
      await loadCases();notice('Назначения условий обновлены.');
    }
    q('folder-operation').close();
  }catch(error){q('operation-error').textContent=error.message;q('operation-error').hidden=false;}
  finally{submit.disabled=false;}
});
function patchCase(entry,changes){
  const previous=Object.fromEntries(Object.keys(changes).map(field=>[field,entry[field]]));
  return api('/api/cases/'+entry.id,'PATCH',{previous,changes});
}
function saveEditedFields(entry,values){
  const changes=Object.fromEntries(Object.entries(values).filter(([field,value])=>
    JSON.stringify(value)!==JSON.stringify(entry[field])));
  return Object.keys(changes).length?patchCase(entry,changes):api('/api/cases/'+entry.id);
}
function conditionScope(entry){
  const input=selectField({selected:'Для выбранных тестов',all:'Для всех тестов проекта'},entry.scope||'selected',
    ()=>work(async()=>{
      input.disabled=true;
      try{await patchCase(entry,{scope:input.value});await loadCases();}
      finally{input.disabled=false;input.value=entry.scope||'selected';}
    })());
  input.className='case-condition';input.setAttribute('aria-label','Область действия для '+entry.name);return input;
}
function appendCondition(meta,entry,role,title){
  const {inherited,assigned}=effectiveConditions(entry,role);
  const choices=cases.filter(x=>x.role===role&&x.scope!=='all');
  if(!inherited.length&&!choices.length)return;
  const group=el('div',null,'case-binding');
  meta.append(group);
  if(inherited.length){
    const shared=el('span',title+': '+inherited.map(c=>c.name).join(', '),'case-inherited');
    shared.append(' ',el('span','Наследуется от проекта','case-source'));
    group.append(shared);
  }
  if(!choices.length)return;
  group.append(el('span',inherited.length?'Дополнительно:':title+':'));
  const select=el('select',null,'case-condition');
  select.setAttribute('aria-label',title+' для '+entry.name);
  select.append(option('','Нет'),...choices.map(x=>option(x.id,x.name)));
  if(assigned.length>1){
    const summary=option('multiple',assigned[0].name+' +'+(assigned.length-1));
    summary.hidden=true;
    select.append(summary);
  }
  const current=assigned.length>1?'multiple':assigned[0]?.id||'';
  select.value=current;
  select.title=title+(assigned.length?': '+assigned.map(c=>c.name).join(', '):'');
  group.append(select);
  select.addEventListener('change',work(async()=>{
    if(select.value===current)return;
    const row=select.closest('tr');
    row.inert=true;
    try {
      const ids=assignedIds(entry,role).filter(id=>inherited.some(x=>x.id===id));
      if(select.value)ids.push(select.value);
      await patchCase(entry,{[role+'s']:ids});
      await loadCases();
      notice(title+(select.value?' сохранено.':' снято.'));
    }catch(error){
      select.value=current;throw error;
    }finally{
      row.inert=false;
      if(select.isConnected)select.focus({preventScroll:true});
    }
  }));
}
const emptyTests='Тестов пока нет. Нажми «Записать тест».';
const caseTables=[
  ['cases','test','Тесты',emptyTests],
  ['before-cases','precondition','Предусловия','Перетащи сюда тест, чтобы сделать его предусловием.'],
  ['after-cases','postcondition','Постусловия','Перетащи сюда тест, чтобы сделать его постусловием.']
];
const moveDialog=q('move-case');
let draggedCase=null;
async function moveCase(entry,role,heading){
  if(!cases.includes(entry)||entry.role===role)return;
  await patchCase(entry,{role,preconditions:[],postconditions:[],
    scope:'selected',group:role==='test'?namedFolder():null});
  selected.delete(entry.id);
  await loadCases();
  notice('Сценарий перенесён в таблицу «'+heading+'».');
}
function chooseTable(entry,target){
  const destinations=q('move-destinations');
  destinations.replaceChildren();
  q('move-name').textContent=entry.name;
  q('move-warning').hidden=!(entry.precondition||entry.postcondition);
  moveDialog.setAttribute('aria-describedby',q('move-warning').hidden?'move-name':'move-name move-warning');
  for(const [,role,heading] of caseTables){
    if(role===entry.role||(target&&role!==target))continue;
    destinations.append(button(target?'Перенести в «'+heading+'»':heading,()=>{
      moveDialog.close();
      return moveCase(entry,role,heading);
    }));
  }
  if(!target&&entry.role==='test')destinations.append(button('В папку…',()=>{moveDialog.close();openOperation('move',[entry.id]);}));
  moveDialog.showModal();
}
q('move-cancel').addEventListener('click',()=>moveDialog.close());
function endDrag(){
  draggedCase=null;
  document.querySelectorAll('.drop-target').forEach(grid=>grid.classList.remove('drop-target'));
}
function enableDrop(wrap,role,heading){
  wrap.addEventListener('dragover',event=>{
    if(!draggedCase||draggedCase.role===role)return;
    event.preventDefault();
    event.dataTransfer.dropEffect='move';
    wrap.classList.add('drop-target');
  });
  wrap.addEventListener('dragleave',event=>{
    if(!wrap.contains(event.relatedTarget))wrap.classList.remove('drop-target');
  });
  wrap.addEventListener('drop',event=>{
    const entry=draggedCase;
    if(!entry||entry.role===role)return;
    event.preventDefault();
    endDrag();
    if(entry.precondition||entry.postcondition)chooseTable(entry,role);
    else work(()=>moveCase(entry,role,heading))();
  });
}
function paintCaseFolders(){
  for(const link of q('cases').querySelectorAll('.case-folder')){
    const path=folderPaths.get(link.dataset.folder)||'В корне проекта';
    link.textContent=path;link.title='Сменить папку: '+path;
    link.setAttribute('aria-label','Сменить папку теста «'+link.dataset.name+'»: '+path);
  }
}
const statusLabels={unrun:'Не запускался',queued:'В очереди',running:'Выполняется',passed:'Пройден',failed:'Ошибка'};
const resultPaths={queued:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2',passed:'M5 12l4.5 5L19 6.5',failed:'M6 6l12 12M18 6L6 18'};
function paintCaseStatuses(){
  for(const badge of q('cases').querySelectorAll('[data-case-status]')){
    const id=badge.dataset.caseStatus, status=liveStatuses[id]||lastStatuses[id]||'unrun';
    if(badge.dataset.state===status)continue;
    badge.dataset.state=status;
    badge.textContent=statusLabels[status];
    if(resultPaths[status])badge.prepend(pathIcon(resultPaths[status]));
    badge.setAttribute('aria-label',statusLabels[status]);
  }
}
function paintCases(){
  endDrag();
  updateExport();
  const total=Object.values(caseCounts).reduce((sum,count)=>sum+count,0);
  q('case-count').textContent=total;
  q('condition-tables').hidden=!project;
  q('folder-heading').textContent=folderView==='all'?'Тесты':folderLabel(folderView);
  q('run-folder').hidden=['all','conditions'].includes(folderView);
  for(const [rootId,role,heading,empty] of caseTables){
    const visible=cases.filter(x=>x.role===role), runnable=role==='test';
    const ring=q(role+'-count');
    const count=caseCounts[role]||0;ring.textContent=count;
    ring.style.setProperty('--share',(total?100*count/total:0)+'%');
    const root=q(rootId);root.replaceChildren();
    const columns=['',runnable?'Название теста':'Название',runnable?'Статус':'Область действия','Шаги','Действия'];
    let all=null;
    if(runnable){
      all=boxCheck('Выбрать все видимые тесты');all.id='select-visible';all.disabled=!visible.length;
      columns[0]=all;
    }
    const {wrap,body}=table(columns,heading);wrap.classList.add('case-grid');
    enableDrop(wrap,role,heading);
    if(!visible.length){
      const cell=body.insertRow().insertCell();cell.colSpan=columns.length;
      const message=folderView==='conditions'?'Чтобы добавить условие, в меню перемещения теста выбери «'+heading+'».':empty;
      const note=el('div',message,'empty');
      if(runnable)note.id='empty-tests';
      cell.append(note);
    }
    all?.addEventListener('change',()=>{
      for(const entry of visible)all.checked?selected.add(entry.id):selected.delete(entry.id);
      for(const check of body.querySelectorAll('input[type=checkbox]')){
        check.checked=all.checked;check.closest('tr').classList.toggle('selected',all.checked);
      }
      selections();
    });
    for(const entry of visible){
      const row=body.insertRow(), pick=row.insertCell();
      if(runnable){
        const check=boxCheck('Выбрать '+entry.name);check.checked=selected.has(entry.id);
        row.classList.toggle('selected',check.checked);
        check.addEventListener('change',()=>{
          check.checked?selected.add(entry.id):selected.delete(entry.id);
          row.classList.toggle('selected',check.checked);selections();
        });
        pick.append(check);
      }
      const title=el('div',null,'case-title');
      const grip=button('⠿',()=>chooseTable(entry),'case-grip');
      grip.setAttribute('aria-label','Переместить '+entry.name);
      grip.setAttribute('aria-haspopup','dialog');
      grip.title='Перетащи в другую таблицу или нажми, чтобы выбрать её';
      const name=button(entry.name,()=>edit(entry),'text-button');name.title=entry.name;
      const titleCell=row.insertCell();
      title.append(grip);
      if(runnable){
        const info=el('div',null,'case-info');
        const meta=el('div',null,'case-meta');
        appendCondition(meta,entry,'precondition','Предусловие');
        appendCondition(meta,entry,'postcondition','Постусловие');
        const path=button('',()=>openOperation('move',[entry.id]),'case-folder');
        path.dataset.folder=entry.group||'';path.dataset.name=entry.name;
        path.setAttribute('aria-haspopup','dialog');
        meta.append(path);info.append(name,meta);title.append(info);
        const badge=el('span',null,'case-status');
        badge.dataset.caseStatus=entry.id;badge.setAttribute('role','img');
        row.insertCell().append(badge);
      }else{
        title.append(name);
        row.insertCell().append(conditionScope(entry));
      }
      titleCell.append(title);
      row.draggable=true;
      row.addEventListener('dragstart',event=>{
        draggedCase=entry;
        event.dataTransfer.effectAllowed='move';
        event.dataTransfer.setData('application/x-qa-case',entry.id);
      });
      row.addEventListener('dragend',endDrag);
      row.insertCell().textContent=entry.steps.length;
      const actions=el('div',null,'row case-row-actions');
      const editButton=iconButton('Править '+entry.name,pencilPath,()=>edit(entry),'subtle');
      const codeButton=iconButton('Посмотреть код '+entry.name,codePath,()=>showCode(entry),'subtle');
      const remove=iconButton('Удалить сценарий «'+entry.name+'»',binPath,()=>confirmDeleteCase(entry),'subtle');
      remove.setAttribute('aria-haspopup','dialog');
      actions.append(editButton,codeButton,remove);
      row.insertCell().append(actions);
    }
    root.append(wrap);
  }
  pageControls(q('case-pages'),casePage,caseTotal,async page=>{casePage=page;await loadCases();});
  paintCaseFolders();paintCaseStatuses();
  updateRecorderEntry();
  selections();
}
async function loadCases(){
  const read=++caseRead;
  const [result,conditions]=await Promise.all([
    api('/api/case-page?'+new URLSearchParams({folder:folderView,page:casePage,size:pageSize})),
    api('/api/conditions')
  ]);
  if(read!==caseRead)return;
  casePage=result.page;
  cases=[...conditions,...result.items];
  caseCounts=result.counts;caseTotal=result.total;
  lastStatuses=result.last_statuses||{};
  paintCases();
}
q('clear-selection').addEventListener('click',()=>{selected.clear();paintCases();q('select-visible')?.focus();});
const templateSelect=q('allure-template');
function showTemplateHint(){
  q('allure-hint').textContent=templateSelect.selectedOptions[0].dataset.hint;
}
templateSelect.addEventListener('change',showTemplateHint);
async function loadProjectConfig(){
  const data=await api('/api/project/config');
  projectStands.show(data);
  templateSelect.value=data.allure_template || 'awesome';
  showTemplateHint();
  templateSelect.disabled=q('save-report-settings').disabled=false;
}
q('report-settings').addEventListener('submit',work(async()=>{
  await api('/api/project/config','PUT',{allure_template:templateSelect.value});
  notice('Шаблон отчёта сохранён.');
}));
function availableBefore(){
  return cases.filter(item=>item.role==='precondition');
}
function chooseRecordingStart(withConditions,guided=false){
  const all=withConditions||guided?availableBefore():[], inherited=all.filter(item=>item.scope==='all');
  q('before-heading').textContent=guided?'По шагам с ИИ':withConditions?'Записать с предусловием':'Записать тест';
  q('guided-case-field').hidden=!guided;
  q('guided-case').required=guided;
  q('before-description').hidden=!all.length||(guided&&!inherited.length);
  q('before-optional').hidden=!guided||!all.length||Boolean(inherited.length);
  const select=q('record-url');
  const stands=projectStands.items;
  select.replaceChildren(...stands.map(({name,url})=>new Option(name&&name!==url?name+' — '+url:url,url)));
  const resume=new Option('Продолжить на странице после предусловий','');
  if(all.length)select.prepend(resume);
  select.selectedIndex=0;
  q('record-url-choice').hidden=!stands.length;
  const choice=q('before-choice');
  const additional=all.filter(item=>item.scope!=='all');
  const submit=q('record-before-form').querySelector('[type=submit]');
  choice.replaceChildren(...additional.map((item,index)=>{
    const check=el('input');check.type='checkbox';check.value=item.id;
    check.checked=withConditions&&!inherited.length&&index===0;
    const name=el('span',item.name);
    const itemLabel=el('label');itemLabel.append(name,check);return itemLabel;
  }));
  q('before-fields').hidden=!additional.length;
  let explicitlySelected=false;
  select.onchange=()=>{explicitlySelected=true;};
  const hasSetup=()=>Boolean(inherited.length||choice.querySelector(':checked'));
  const syncSubmit=()=>{
    const selected=hasSetup();
    submit.disabled=withConditions&&!selected;
    if(guided&&all.length){
      resume.disabled=!selected;
      if(selected&&!explicitlySelected)select.value='';
      else if(!selected&&!select.value)select.selectedIndex=stands.length?1:-1;
    }
  };
  choice.onchange=syncSubmit;syncSubmit();
  q('before-inherited').hidden=!inherited.length;
  q('before-inherited').textContent='От проекта: '+inherited.map(item=>item.name).join(', ');
  q('record-before-form').onsubmit=work(async()=>{
    const before=hasSetup()?[...choice.querySelectorAll('input:checked')].map(item=>item.value):null;
    q('record-before').close();
    if(recordingState==='idle')await openRecording(before,select.value,guided?q('guided-case').value:null);
  });
  q('record-before').showModal();
}
q('choose-before').addEventListener('click',()=>chooseRecordingStart(true));
q('open-guided').addEventListener('click',()=>chooseRecordingStart(false,true));
q('cancel-before').addEventListener('click',()=>q('record-before').close());
q('open-recorder').addEventListener('click',work(()=>{
  if(recordingState==='idle'&&projectStands.items.length>1)chooseRecordingStart(false);
  else return openRecording();
}));
async function openRecording(before=null,selectedUrl='',testCase=null){
  if(recordingDraft){
    edit(recordingDraft,{draft:true});
    return;
  }
  if(recordingState==='idle'){
    guidedCase=testCase;
    recordBefore=before||[];recordWithConditions=before!==null;recordGroup=namedFolder();
    openAfterSetup=recordWithConditions&&Boolean(selectedUrl);
  }
  const firstBefore=recordWithConditions&&(availableBefore().find(item=>item.scope==='all')||availableBefore().find(item=>item.id===recordBefore[0]));
  active=null;steps=[];q('step-list').replaceChildren();
  q('case-name').value=recordingName||'Новый UI-тест';
  q('case-url').value=selectedUrl||recordingUrl||firstBefore?.url||projectStands.primary||'';
  q('editor-notice').hidden=true;
  setEditorMode(recordingState==='idle'?'setup':'capture');
  editor.showModal();
  if(recordingState==='idle'){
    if(projectStands.primary||firstBefore)await startRecording();
    else q('case-url').focus();
  }else if(recordingState==='finished'&&recordingWorkflow==='draft'){
    await reviewRecording();
  }else{
    paintLive(liveSteps,true);
    q('case-name').focus();
  }
}
async function startRecording(){
  if(recorderStarting||recordingState!=='idle'||!q('case-url').reportValidity())return;
  recordingUrl=q('case-url').value.trim();recordingName=q('case-name').value;
  recorderStarting=true;setEditorMode('capture');
  try{
    await api('/api/recording/start','POST',{url:recordingUrl,group:recordGroup,preconditions:recordBefore,
      with_conditions:recordWithConditions,open_after_setup:openAfterSetup,...(guidedCase===null?{}:{guided_case:guidedCase})});
    guidedCase=null;
    // The worker has started even if the first status request fails.
    recordingState='recording';recordingWorkflow='draft';
    await recording({retry:true});
  }catch(error){
    if(error.name!=='AbortError'&&recordingState==='idle')setEditorMode('setup');
    throw error;
  }finally{
    recorderStarting=false;updateEditorControls();
  }
}
q('start-record').addEventListener('click',work(startRecording));
function newStep(action='goto'){
  const pageAction = action==='goto'||action==='has_url';
  return {action,title:actions[action],locator:pageAction||tabActions.has(action)?null:{by:'role',value:'button',name:null,exact:true},value:pageAction?(q('case-url').value||demoUrl):needsValue.has(action)?'':null,secret:null};
}
function syncDraftSteps(){
  if(editor.dataset.mode==='draft'&&recordingDraft){
    recordingDraft.steps=steps;
    paintRecordingCode(steps,q('case-url').value);
    updateEditorControls();
  }
}
function locatorInput(l){
  if(l.by==='css')return l.value;
  if(l.by==='role')return 'role='+l.value+(l.name==null?'':'[name='+JSON.stringify(l.name)+']');
  return l.by+'='+l.value;
}
function parseLocatorInput(raw){
  const value=raw.trim();
  const role=value.match(/^role=([\w-]+)(?:\[name=("(?:[^"\\]|\\.)*")\])?$/);
  if(role){
    try{return {by:'role',value:role[1],name:role[2]?JSON.parse(role[2]):null};}catch{}
  }
  const field=value.match(/^(text|label|alt|title|placeholder|test_id|data-testid)=(.*)$/s);
  if(field)return {by:field[1]==='data-testid'?'test_id':field[1],value:field[2],name:null};
  const xpath=/^(?:\(*\.?\/|\.\.)/.test(value);
  return {by:'css',value:xpath&&!value.startsWith('//')?'xpath='+value:value,name:null};
}
function locatorKind(l){
  if(l.by!=='css')return locatorKinds[l.by]||l.by;
  if(/^(?:xpath=|\/\/|\.\.|\(+\/\/)/.test(l.value))return 'XPath';
  if(/^(?:id=|#[\w\u0080-\uffff-]+$)/.test(l.value))return 'HTML ID';
  if(l.value.startsWith('role='))return 'Селектор Playwright';
  return 'CSS';
}
function addLocatorField(grid,step,i){
  const l=step.locator;
  const block=el('div',null,'step-locator');
  const line=el('div',null,'locator-entry');
  const info=el('div',null,'row locator-info'), hint=el('small',null,'locator-detected');
  hint.id='locator-kind-'+i;hint.setAttribute('aria-live','polite');
  const mode=selectField({exact:'Совпадает целиком',partial:'Содержит фрагмент'},l.exact===false?'partial':'exact',v=>l.exact=v==='exact');
  mode.setAttribute('aria-label','Совпадение');
  function describe(){
    mode.hidden=['test_id','css'].includes(l.by)||(l.by==='role'&&!l.name);
    hint.textContent=locatorKind(l)+(l.by==='role'&&l.name?' · имя элемента':'');
    if(l.by==='css'&&/^[\w-]+$/.test(l.value))hint.textContent+=' · Для поиска по ID добавь # в начале';
    input.setCustomValidity(!l.value?'Введи локатор.':l.value.length>1000||l.name?.length>400?'Слишком длинный локатор.':'');
  }
  const input=field(locatorInput(l),v=>{
    Object.assign(l,parseLocatorInput(v));
    describe();
  },{required:true,spellcheck:false,placeholder:'#rating, //a[@id="rating"] или text=Рейтинг'},wrappingField());
  input.id='step-locator-input';
  input.setAttribute('aria-describedby',hint.id);
  const caption=el('label','Локатор');caption.htmlFor=input.id;
  line.append(input,button('Подобрать локатор',()=>{
    if(!input.reportValidity())return;
    openSuggestion({step_index:i,title:step.title,url:stepUrl(steps,i,q('case-url').value.trim()),locator:l});
  },'subtle step-suggest'));
  info.append(caption,hint,mode);
  block.append(info,line);
  if(l.within||l.has||l.has_text)block.append(el('small',locatorDetails(l,false).join(' · '),'locator-scope'));
  const previous=grid.querySelector('.step-locator');
  if(previous)previous.replaceWith(block);else grid.append(block);
  describe();
}
function moveStep(from,to){
  if(from===to||to<0||to>=steps.length)return;
  const [step]=steps.splice(from,1);
  steps.splice(to,0,step);
  paintSteps();
  q('step-list').querySelectorAll('.step-grip')[to].focus();
}
function stepReordering(root){
  const hint=q('step-move-hint');
  hint.hidden=true;
  let dragged=null, selected=null;
  function clearSelection(){
    if(selected===null)return;
    root.children[selected].querySelector('.step-grip').setAttribute('aria-pressed','false');
    selected=null;
    hint.hidden=true;
  }
  return function createGrip(row,i){
    const grip=button('⠿',()=>{
      if(selected!==null){
        const from=selected;
        clearSelection();
        moveStep(from,i);
        return;
      }
      selected=i;
      grip.setAttribute('aria-pressed','true');
      hint.textContent='Нажми на ручку другой строки, чтобы переместить шаг '+(i+1)+'. Повторное нажатие отменит выбор.';
      hint.hidden=false;
    },'case-grip step-grip');
    grip.disabled=steps.length<2;
    grip.draggable=!grip.disabled;
    grip.setAttribute('aria-label','Переместить шаг '+(i+1));
    grip.setAttribute('aria-pressed','false');
    grip.title='Перетащи шаг или перемести стрелками на клавиатуре';
    grip.addEventListener('keydown',event=>{
      if(event.key==='Escape'&&selected!==null){
        event.preventDefault();
        clearSelection();
        return;
      }
      if(!['ArrowUp','ArrowDown'].includes(event.key))return;
      event.preventDefault();
      moveStep(i,i+(event.key==='ArrowUp'?-1:1));
    });
    grip.addEventListener('dragstart',event=>{
      clearSelection();
      dragged=i;
      event.dataTransfer.effectAllowed='move';
      event.dataTransfer.setData('application/x-qa-step',String(i));
      event.dataTransfer.setDragImage(row,12,16);
      row.classList.add('dragging');
    });
    grip.addEventListener('dragend',()=>{
      dragged=null;
      row.classList.remove('dragging');
      root.querySelector('[data-drop]')?.removeAttribute('data-drop');
    });
    row.addEventListener('dragover',event=>{
      if(dragged===null||dragged===i)return;
      event.preventDefault();
      event.dataTransfer.dropEffect='move';
      row.dataset.drop=dragged<i?'after':'before';
    });
    row.addEventListener('dragleave',event=>{
      if(!row.contains(event.relatedTarget))delete row.dataset.drop;
    });
    row.addEventListener('drop',event=>{
      if(dragged===null)return;
      event.preventDefault();
      moveStep(dragged,i);
    });
    return grip;
  };
}
const stepDialog=q('step-dialog'), stepFields=q('step-fields');
let stepEdit=null;
async function refreshStepVariables(){
  await projectVariables.load();
  document.querySelectorAll('.step-variable').forEach(picker=>picker.refreshOptions());
  if(recordingState==='recording'&&editor.open&&liveSteps.some(s=>s.variable_id))paintLive(liveSteps,true);
}
function variableOptions(picker,selected=''){
  const items=projectVariables.items();
  picker.replaceChildren(option('',items.length?'Выбери переменную':'Нет переменных в проекте'));
  for(const item of items)picker.append(option(item.id,item.name));
  if(selected&&!items.some(item=>item.id===selected))picker.append(option(selected,'Переменная недоступна'));
  picker.value=selected;
  picker.title=items.length?'':'Создай переменную в настройках проекта.';
}
// Retain the local source only for this editing session, never in the stored variable binding.
const localFills=new WeakMap();
function fillFields(grid,step,original,{live=false,guided=false}={}){
  const block=el('div',null,'step-fill'), line=el('div',null,'fill-source');
  const toolbar=el('div',null,'capture-tools'), output=el('div',null,'fill-control');
  toolbar.setAttribute('role','group');toolbar.setAttribute('aria-label','Источник значения');
  const literal=button('Значение',()=>choose(false),'');
  const variable=button('Переменная',()=>choose(true),'');
  toolbar.append(literal,variable);
  const fallback=step.variable_id?localFills.get(original):step;
  const local={value:fallback?.value??'',secret:fallback?.secret,password_token:fallback?.password_token,
    input_origin:fallback?.input_origin??step.input_origin};
  let manual;
  if(guided){
    manual=el('small','Ввод из сценария. Изменить текст можно в черновике после записи.');
    literal.disabled=Boolean(step.variable_id);
  }else if(live){
    manual=field('',()=>{}, {type:step.has_password||step.variable_id?'password':'text',maxLength:2048,
      autocomplete:'off',placeholder:step.variable_id?'Введи новое значение':'Оставь пустым, чтобы сохранить ввод'});
    manual.setAttribute('aria-label','Значение');
  }else if(local.password_token){
    local.value=null;
    manual=el('small','Пароль сохранён локально и подставится при запуске.');
  }else if(local.secret){
    local.value=null;
    manual=field(local.secret,v=>local.secret=v,{required:true,placeholder:'Имя переменной окружения'});
    manual.setAttribute('aria-label','Переменная окружения');
  }else{
    manual=field(local.value,v=>local.value=v,{maxLength:2048,placeholder:'Введи значение'});
    manual.setAttribute('aria-label','Значение');
  }
  const picker=el('select',null,'step-variable');
  picker.required=true;
  picker.setAttribute('aria-label','Переменная проекта');
  let selected=step.variable_id||'', bound=Boolean(selected);
  picker.refreshOptions=()=>variableOptions(picker,selected);
  picker.onchange=()=>{selected=picker.value;};
  const heading=el('div','Данные для ввода','field-caption');
  function choose(useVariable){
    bound=useVariable;
    literal.setAttribute('aria-pressed',String(!bound));
    variable.setAttribute('aria-pressed',String(bound));
    heading.textContent=bound?'Переменная проекта':local.secret?'Переменная окружения':'Данные для ввода';
    if(bound)picker.refreshOptions();
    output.replaceChildren(bound?picker:manual);
  }
  choose(bound);
  line.append(toolbar,output);block.append(heading,line);grid.append(block);
  if(live){
    block.append(el('small','Изменится только этот шаг. На открытой странице сохранится прежний ввод.'));
    return ()=>{
      if(bound){
        if(!picker.value)throw Error(projectVariables.items().length?'Выбери переменную.':'Добавь переменную в настройках проекта.');
        return picker.value===step.variable_id?null:{variable_id:picker.value};
      }
      if(guided)return null;
      if(!manual.value&&step.variable_id)throw Error('Введи новое значение или выбери переменную.');
      return manual.value?{value:manual.value}:null;
    };
  }
  return ()=>{
    if(!bound){
      delete step.variable_id;
      Object.assign(step,local);
      return;
    }
    localFills.set(step,local);
    if(!step.input_origin){
      try{step.input_origin=new URL(q('case-url').value).origin;}catch{/* The test form validates the URL. */}
    }
    Object.assign(step,{variable_id:picker.value,value:null,secret:null,password_token:null});
  };
}
function stepFieldsForEdit(){
  const {step,index,original}=stepEdit;
  const grid=stepFields;
  grid.replaceChildren();
  stepEdit.applyValue=null;
  const kind=selectField(actions,step.action,action=>{
    const next=action===original?.action?structuredClone(original):newStep(action);
    if(step.title!==actions[step.action])next.title=step.title;
    if(next.locator&&step.locator)next.locator=step.locator;
    if(action==='link_destination'&&steps[index-1]?.action==='click')next.locator=structuredClone(steps[index-1].locator);
    stepEdit.step=next;
    stepFieldsForEdit();
    grid.querySelector('select').focus();
  });
  const description=field(step.title,v=>step.title=v,{required:true,maxLength:180},wrappingField());
  const intro=el('div',null,'step-intro');
  intro.append(label('Действие',kind),label('Описание в отчёте',description));
  grid.append(intro);
  const clicked=steps[index-1];
  if(step.action==='link_destination'&&clicked?.action==='click'&&sameLocator(clicked.locator,step.locator)){
    grid.append(el('small','Локатор задаётся в предыдущем шаге «'+clicked.title+'».'));
  }else if(step.locator)addLocatorField(grid,step,index);
  if(step.action==='fill')stepEdit.applyValue=fillFields(grid,step,original);
  else if(needsValue.has(step.action)){
    const caption={goto:'Адрес страницы',has_url:'Ожидаемый адрес страницы',has_text:'Ожидаемый текст',has_value:'Ожидаемое значение',
      link_destination:'Ожидаемый адрес перехода',press:'Клавиша',select_option:'Значение варианта'}[step.action]||'Значение';
    grid.append(label(caption,field(step.value,v=>step.value=v,{required:!['has_value','select_option'].includes(step.action),maxLength:2048})));
  }
}
function openStep(index){
  const original=steps[index];
  stepEdit={index,original,source:steps,step:original?structuredClone(original):newStep('visible')};
  q('step-heading').textContent=original?'Шаг '+(index+1):'Новый шаг';
  stepFieldsForEdit();
  stepDialog.showModal();
  stepFields.scrollTop=0;
}
q('cancel-step').onclick=()=>stepDialog.close();
stepDialog.addEventListener('close',()=>{
  if(stepDialog.open)return;
  stepEdit=null;
  stepFields.replaceChildren();
});
editor.addEventListener('close',()=>{
  if(editor.open)return;
  editorSource=null;
  locatorDialog.close();
  stepDialog.close();
});
q('step-form').addEventListener('submit',event=>{
  event.preventDefault();
  const {step,original,index,source,applyValue}=stepEdit;
  if(source!==steps||steps[index]!==original){
    stepDialog.close();notice('Шаг изменился. Открой его заново.',true);return;
  }
  applyValue?.();
  const check=steps[index+1];
  if(step.action==='click'&&original?.action==='click'&&check?.action==='link_destination'&&sameLocator(check.locator,original.locator)){
    check.locator=structuredClone(step.locator);
  }
  steps[index]=step;
  stepDialog.close();
  paintSteps();
  q('step-list').querySelectorAll('.step-edit')[index].focus();
});
function stepActions(edit,remove){
  const buttons=el('div',null,'live-row-actions');
  buttons.append(edit,remove);
  return buttons;
}
function paintSteps(){
  const root=q('step-list');
  const {wrap,body}=table(['№','Шаг','Локатор','Действия'],'Шаги и локаторы');
  const createGrip=stepReordering(body);
  steps.forEach((step,i)=>{
    const row=body.insertRow();row.className='step-row';
    const position=el('div',null,'step-position');
    position.append(createGrip(row,i),String(i+1));
    row.insertCell().append(position);
    row.insertCell().append(el('span',step.title||actions[step.action],'step-title'));
    const target=step.action==='goto'?step.value:locatorText(step.locator);
    row.insertCell().append(el('code',target));
    const edit=iconButton('Править шаг '+(i+1),pencilPath,()=>openStep(i),'subtle step-edit');
    const remove=iconButton('Удалить шаг '+(i+1),binPath,()=>{
      steps.splice(i,1);paintSteps();
      const next=root.querySelectorAll('.step-edit')[Math.min(i,steps.length-1)];
      (next||q('add-step')).focus();
    },'subtle live-remove');
    row.insertCell().append(stepActions(edit,remove));
  });
  root.replaceChildren(steps.length?wrap:el('p','Добавь первый шаг теста.','case-section-note'));
  syncDraftSteps();
}
let editorSource=null;
function edit(current, {draft=false}={}){
  active=current?.id??null;
  editorSource=active?current:null;
  q('case-name').value=current?.name??'';q('case-url').value=current?.url??demoUrl;
  steps=current?structuredClone(current.steps):[newStep()];
  setEditorMode(draft?'draft':'case',current);
  conditionSummary(current);
  q('editor-notice').hidden=true;
  paintSteps();
  if(!editor.open)editor.showModal();
  if(draft&&draftWarning)notice(draftWarning,true);
  q('edit-case').querySelector('.editor-body').scrollTop=0;
  q('case-name').focus({preventScroll:true});
}
q('add-step').addEventListener('click',()=>openStep(steps.length));
q('close-edit').addEventListener('click',()=>editor.close());
editor.addEventListener('cancel',e=>{if(q('close-edit').disabled)e.preventDefault();});
q('case-name').addEventListener('input',()=>{
  if(editor.dataset.mode!=='case')recordingName=q('case-name').value;
  if(editor.dataset.mode==='draft')recordingDraft.name=recordingName;
});
q('case-url').addEventListener('input',()=>{
  if(editor.dataset.mode==='draft'){
    recordingDraft.url=q('case-url').value;
    paintRecordingCode(steps,recordingDraft.url);
  }
});
q('edit-case').addEventListener('submit',work(async()=>{
  if(editorBusy||q('edit-case').hidden)return;
  const mode=editor.dataset.mode;
  if(mode==='setup'){await startRecording();return;}
  if(q('save-edit').disabled || (mode==='capture' && (guidedState || guidedCase!==null)))return;
  if(mode==='capture'&&recordingState==='recording'){await stopRecording(true);return;}
  if(mode==='case')manuals.beforeAutoSave();
  editorBusy=true;updateEditorControls();
  try {
    const invalid=steps.findIndex((s,i)=>s.action==='link_destination'&&
      (steps[i-1]?.action!=='click'||!sameLocator(steps[i-1].locator,s.locator)));
    if(invalid>=0)throw Error('Шаг '+(invalid+1)+' с проверкой адреса должен идти сразу после клика по той же ссылке.');
    const data={name:q('case-name').value.trim(),url:q('case-url').value.trim(),steps};
    if(mode==='draft'){
      const {id,...original}=recordingDraft;
      await api('/api/recording/save','POST',{...original,...data});
    }else if(mode==='capture'){
      await api('/api/recording/finish','POST',{name:data.name});
    }else if(active){
      await saveEditedFields(editorSource,data);
    }else{
      await api('/api/cases','POST',data);
    }
    const keepManual=mode==='case'&&manuals.hasDraft();
    if(keepManual){
      // The editor stays open. Compare the next edit with the fields still on screen.
      editorSource={...editorSource,...data,steps:structuredClone(steps)};
      q('manual-origin').textContent='Автотест · '+data.name;
    }else editor.close();
    if(mode!=='case'){recordingState='idle';resetLive();}
    await loadCases();
    notice(keepManual?'Автотест сохранён. В ручном тест-кейсе остались несохранённые изменения.':'Тест сохранён.');
  }finally{
    editorBusy=false;updateEditorControls();
  }
}));
function confirmDeleteCase({id,name}){
  openAction({heading:'Удалить сценарий?',description:'«'+name+'». Старые прогоны сохранятся. Связанный ручной тест-кейс больше не будет доступен в редакторе.',danger:true,
    run:async()=>{await api('/api/cases/'+id,'DELETE');selected.delete(id);editor.close();await loadCases();notice('Сценарий удалён.');}
  });
}
q('delete-case').addEventListener('click',()=>{
  const entry=cases.find(item=>item.id===active);
  if(entry)confirmDeleteCase(entry);
});
function resetLive(){
  guidedCase=guidedState=null;
  draftWarning='';recordingRetry=false;
  legacyStepTools=false;
  paintInspector(null);
  closeVariablePicker();
  liveEdits.clear();liveDeleted.clear();liveSteps=[];liveSignature='';liveStepDialog.close();
  recordingDraft=null;recordBefore=[];recordWithConditions=false;recordGroup=null;recordingName=recordingUrl='';
  q('live-code').hidden=true;q('live-code-output').textContent='';
  q('live-steps').replaceChildren();
}
function livePatch(raw,i){
  const found=liveEdits.get(i);
  return found&&found.action===raw.action&&sameLocator(found.original,raw.locator)?found.patch:{};
}
function updateLive(raw,i,patch){
  liveEdits.set(i,{action:raw.action,original:raw.locator,patch:{...livePatch(raw,i),...patch}});
}
function isLiveDeleted(raw,i){
  const deleted=liveDeleted.get(i);
  return Boolean(deleted&&deleted.action===raw.action&&sameLocator(deleted.locator,raw.locator));
}
function retainedLive(captured){
  return captured.flatMap((raw,i)=>isLiveDeleted(raw,i)?[]:[{...raw,...livePatch(raw,i)}]);
}
// Workers started before click roles were recorded still send the original automatic title.
function describeRecordedClick(step){
  if(step.action!=='click'||!/^Нажать «.+»$/u.test(step.title))return step;
  const locator=step.locator;
  let role=locator?.by==='role'?locator.value:null;
  if(locator?.by==='css'){
    const tag=locator.value.match(/(?:^| > )(a|button|footer):nth-of-type\(\d+\)$/)?.[1];
    if(tag)role={a:'link',button:'button',footer:'contentinfo'}[tag];
  }
  if(role==='contentinfo')return {...step,title:'Нажать на подвал страницы'};
  if(role!=='link'&&role!=='button')return step;
  return {...step,title:step.title.replace('Нажать',role==='link'?'Нажать ссылку':'Нажать кнопку')};
}
function paintLiveCode(captured){
  paintRecordingCode(retainedLive(captured),recordingUrl||projectStands.primary||demoUrl);
}
function paintRecordingCode(items,url){
  const preview=q('live-code'), output=q('live-code-output');
  preview.hidden=!items.length;
  const previewSteps=items.map(s=>{
    if(s.action==='fill'&&!s.secret)return {...s,value:'<значение скрыто>'};
    if(s.action==='press'&&s.value==null)return {...s,value:'Enter'};
    if(s.action==='select_option'&&s.value==null)return {...s,value:'<выбранный вариант>'};
    return s;
  });
  try{
    renderPython(output,items.length?scenarioCode({...recordingDraft,url,steps:previewSteps,preconditions:recordingDraft?.preconditions||recordBefore},{includeConditions:true}):'');
  }catch{
    output.textContent='Проверь действие и локатор в редакторе шагов.';
  }
}
function pathIcon(path){
  const ns='http://www.w3.org/2000/svg', icon=document.createElementNS(ns,'svg'), stroke=document.createElementNS(ns,'path');
  icon.setAttribute('viewBox','0 0 24 24');icon.setAttribute('aria-hidden','true');
  stroke.setAttribute('d',path);icon.append(stroke);
  return icon;
}
function iconButton(label,path,fn,cls){
  const control=button(null,fn,'icon-button '+cls);
  control.append(pathIcon(path));
  control.setAttribute('aria-label',label);control.title=label;
  return control;
}
// Servers already running during a UI update may only accept {mode} for pause and record.
let legacyStepTools=false;
async function legacyStepTool(mode,version,checkSteps){
  const owner=project, deadline=performance.now()+4000;
  while(project===owner&&!stopping){
    const state=await api('/api/recording');
    if(state.status!=='recording'||!state.inspector?.version||
       (version&&version!==state.inspector.version)||(checkSteps&&!checkSteps(state.steps))||
       (mode==='record'&&state.guided?.phase!=='paused'))break;
    try{
      const result=await api('/api/recording/tool','POST',{mode});
      return {...result,was_paused:result.was_paused??state.inspector.paused,legacyTool:true};
    }catch(error){
      // Older workers reject commands while a locator lookup holds their lock.
      if(error.status!==409||error.message!=='Дождитесь ответа браузера записи.'||performance.now()>=deadline)throw error;
      await new Promise(resolve=>setTimeout(resolve,150));
    }
  }
  throw Error('Состояние записи изменилось. Открой шаг заново.');
}
async function pauseRecorder(){
  const {paused,version}=inspector;
  let result;
  try{
    result=legacyStepTools?await legacyStepTool('pause',version):
      await api('/api/recording/tool','POST',{mode:'pause',version});
  }catch(error){
    if(!version||legacyStepTools||error.status!==422)throw error;
    result=await legacyStepTool('pause',version);
    legacyStepTools=true;
  }
  paintInspector(result.inspector);
  return {...result,was_paused:result.was_paused??paused};
}
async function pauseForStep(i){
  if(!guidedState)return null;
  if(toolBusy||!inspector?.version)throw Error('Дождись состояния записи.');
  toolBusy=true;updateEditorControls();
  try{
    const result=await pauseRecorder();
    if(recordingState!=='recording'||!liveSteps[i])
      throw Error('Шаги изменились. Выбери шаг заново.');
    return result;
  }finally{toolBusy=false;updateEditorControls();}
}
async function resumeAfterStep(pause,version,active,saved,checkSaved){
  if(!pause||pause.was_paused||stopping||!active())return;
  toolBusy=true;updateEditorControls();
  try{
    const resumed=pause.legacyTool?await legacyStepTool('record',version,saved&&!version?checkSaved:null):
      await api('/api/recording/tool','POST',{mode:'record',version});
    if(active())paintInspector(resumed.inspector);
  }catch(error){
    if(active())notice((saved?'Изменения сохранены. ':'')+
      'Не удалось продолжить запись. '+error.message+' Для повторной попытки нажми «Продолжить».',true);
  }finally{toolBusy=false;updateEditorControls();}
}
async function deleteLiveStep(i,number){
  const raw=liveSteps[i], owner=project;
  if(!raw||recordingState!=='recording'||isLiveDeleted(raw,i))return;
  const pause=await pauseForStep(i), version=pause?.inspector.version;
  const paired=version&&raw.action==='click'&&liveSteps[i+1]?.action==='link_destination';
  let updated=null;
  openAction({heading:'Удалить шаг '+number+'?',description:paired?'Из записи будут удалены клик и связанная с ним проверка адреса перехода.':'Шаг будет исключён из записи без возможности восстановления.',danger:true,
    run:async()=>{
      if(project!==owner||recordingState!=='recording')throw Error('Запись завершилась. Удали шаг в редакторе записи.');
      const current=liveSteps[i];
      if(!current||current.action!==raw.action||!sameLocator(current.locator,raw.locator))throw Error('Шаг изменился. Открой его заново.');
      if(version){
        updated=await api('/api/recording/edit-step','POST',{version,index:i,delete:true});
        return;
      }
      liveDeleted.set(i,{action:current.action,locator:current.locator});liveEdits.delete(i);
      paintLive(liveSteps,true);
    }
  });
  if(pause){
    const active=()=>project===owner&&recordingState==='recording'&&!stopping;
    const remaining=liveSteps.filter((_,j)=>j!==i&&(!paired||j!==i+1));
    const checkSaved=items=>items?.length===remaining.length&&items.every((item,j)=>
      item.action===remaining[j].action&&sameLocator(item.locator,remaining[j].locator));
    actionDialog.addEventListener('close',work(async()=>{
      await resumeAfterStep(pause,updated?updated.version:version,active,updated,checkSaved);
      if(active())await recording();
    }),{once:true});
  }
}
function locatorText(locator){
  if(!locator)return '—';
  const kind=locator.by==='css'&&locator.value.startsWith('#')?'CSS':locatorKind(locator);
  const selector=kind+': '+locator.value+(locator.name?' · '+locator.name:'');
  return [selector,...locatorDetails(locator)].join('\n');
}
function locatorDetails(locator,showMatch=true){
  const parts=[];
  if(showMatch&&locator.exact===false&&!['css','test_id'].includes(locator.by))parts.push('Частичное совпадение');
  if(locator.within)parts.push('Область поиска: '+locatorText(locator.within));
  if(locator.has)parts.push('Вложенный элемент: '+locatorText(locator.has));
  if(locator.has_text)parts.push('Содержит текст: '+locator.has_text);
  return parts;
}

const liveStepDialog=q('live-step-dialog');
let liveDialogIndex=-1;
function locatorTabs(toolbar,panels,onSwitch){
  const tabs=el('div',null,'segmented locator-tabs');
  tabs.setAttribute('role','tablist');
  tabs.setAttribute('aria-label','Способ выбора локатора');
  const names=['Базовый','Ручной','ИИ'];
  function switchTo(index,focus){
    panels.forEach((panel,i)=>{
      const tab=tabs.children[i];
      panel.hidden=i!==index;
      tab.setAttribute('aria-selected',String(i===index));
      tab.tabIndex=i===index?0:-1;
    });
    onSwitch(panels[index]);
    if(focus)tabs.children[index].focus();
  }
  panels.forEach((panel,i)=>{
    const tab=button(names[i],()=>switchTo(i,true));
    tab.id='locator-tab-'+i;panel.id='locator-panel-'+i;
    tab.setAttribute('role','tab');tab.setAttribute('aria-controls',panel.id);
    panel.setAttribute('role','tabpanel');panel.setAttribute('aria-labelledby',tab.id);
    tab.addEventListener('keydown',event=>{
      const n=panels.length;
      const next={ArrowLeft:(i+n-1)%n,ArrowRight:(i+1)%n,Home:0,End:n-1}[event.key];
      if(next===undefined)return;
      event.preventDefault();switchTo(next,true);
    });
    tabs.append(tab);
  });
  toolbar.prepend(tabs);
  switchTo(0,false);
}
function liveLocatorChoices(root,original,active,title){
  const toolbar=el('div',null,'topline locator-toolbar');
  const automatic=el('div',null,'row locator-actions');
  const manualActions=el('div',null,'row locator-actions');
  const result=q('live-step-result');
  let batch=null, manualMode=false, showingAI=false, aiRequested=false;
  const manual=wrappingField(), count=el('small',null,'locator-count');
  manual.spellcheck=false;manual.placeholder='#rating, //a[@id="rating"] или text=Рейтинг';
  count.setAttribute('role','status');
  const manualRow=el('div',null,'live-manual');
  const scope=el('small',null,'locator-scope');
  const manualCheck=button('Проверить локатор',async()=>{
    const version=++checkVersion;
    const locator=readLocator();
    if(!locator.value){result.textContent='Введи локатор.';return;}
    manualCheck.disabled=true;
    result.textContent='Проверяю…';count.textContent='';
    try{
      const answer=await api('/api/recording/check-locator','POST',locator);
      if(active()&&version===checkVersion)showCheck(answer,count);
    }catch(error){if(active()&&version===checkVersion)result.textContent=error.message;}
    finally{manualCheck.disabled=false;}
  },'subtle');
  let checkVersion=0, typed=false, manualBase=original;
  function showCheck(answer,output){
    output.textContent='Совпадений: '+answer.matches;
    result.textContent=answer.highlighted?'Элемент подсвечен в браузере записи.':
      answer.stale?'Страница изменилась. Обнови варианты локаторов.':
      !answer.matches?'Элемент не найден на открытой странице.':
      answer.matches===1?'Элемент скрыт или недоступен для подсветки.':'Уточни локатор, чтобы выбрать один элемент.';
  }
  function showScope(locator){
    scope.textContent=locatorDetails(locator).join(' · ');
    scope.hidden=!scope.textContent;
  }
  function syncSelection(){
    if(manualMode&&typed)return;
    checkVersion++;result.textContent='';
    if(typed)return;
    const item=selectedItem()??{locator:original};
    manualBase=item.locator;
    manual.value=locatorInput(manualBase);
    showScope(manualBase);
    count.textContent=matchText(item);
  }
  function matchText(item){
    // The recorder only issues a token for verified, single-node matches.
    return 'Совпадений: '+(item.matches??(item.token?1:'—'));
  }
  function selectedItem(){
    return (showingAI?ai:base).selected;
  }
  function readLocator(){
    if(!typed)return manualBase;
    const locator={...manualBase,...parseLocatorInput(manual.value)};
    if(['css','test_id'].includes(locator.by))locator.exact=true;
    return locator;
  }
  manual.addEventListener('input',()=>{
    typed=true;checkVersion++;
    showScope(readLocator());
    count.textContent='Совпадений: —';result.textContent='';
  });
  manualRow.append(label('Ручной локатор',manual),scope);
  manualActions.append(count,manualCheck);
  function section(title){
    const panel=el('div'), head=el('h3',title,'locator-heading');
    const note=el('p',null,'locator-note'), list=el('div',null,'locator-options');
    list.setAttribute('role','radiogroup');list.setAttribute('aria-label',title);
    note.setAttribute('role','status');
    panel.append(head,note,list);
    return {panel,note,list,selected:null};
  }
  const refresh=button('Обновить',()=>loadOptions());
  const base=section('Базовые локаторы');
  const ai=section('Локаторы от ИИ');
  automatic.append(refresh);toolbar.append(automatic,manualActions);
  root.append(toolbar,base.panel,manualRow,ai.panel);
  locatorTabs(toolbar,[base.panel,manualRow,ai.panel],panel=>{
    manualMode=panel===manualRow;
    automatic.hidden=manualMode;manualActions.hidden=!manualMode;
    checkVersion++;result.textContent='';
    if(manualMode)return;
    showingAI=panel===ai.panel;
    syncSelection();
    if(showingAI&&!aiRequested&&batch)suggest();
  });
  function choice(item,highlight){
    return api('/api/recording/locator-choice','POST',{token:item.token,index:item.index,highlight});
  }
  function option(item,recommended,generated=false){
    const source=generated?ai:base;
    const row=el('div',null,'locator-option');
    const radio=el('input');radio.type='radio';radio.name=generated?'ai-locator':'base-locator';
    const current=sameLocator(original,item.locator);
    if(current){
      source.selected=item;radio.checked=true;
      if(showingAI===generated)syncSelection();
    }
    radio.addEventListener('change',()=>{source.selected=item;syncSelection();});
    const description=el('span',null,'locator-description');
    const caption=el('span',locatorKind(item.locator),'locator-kind');
    if(recommended)caption.append(el('span','Рекомендуется','locator-best'));
    if(current)caption.append(el('span','Текущий','locator-current'));
    description.append(caption,el('code',pyLocator(item.locator)));
    if(item.reason)description.append(el('small',item.reason));
    const label=el('label',null,'inline');label.append(radio,description);
    const matches=el('small',matchText(item),'locator-count');
    matches.setAttribute('role','status');
    const check=button('Проверить',async()=>{
      const version=++checkVersion;
      check.disabled=true;result.textContent='Проверяю…';
      try{
        const answer=item.token?await choice(item,true):await api('/api/recording/check-locator','POST',original);
        if(active()&&version===checkVersion){
          item.matches=answer.matches;
          showCheck(answer,matches);
          if(item===selectedItem()&&!typed)count.textContent=matches.textContent;
        }
      }catch(error){if(active()&&version===checkVersion){matches.textContent='Совпадений: —';result.textContent=error.message;}}
      finally{check.disabled=false;}
    },'subtle');
    check.title='Проверить локатор и подсветить элемент на стенде';
    const actions=el('div',null,'locator-check');
    actions.append(check,matches);
    row.append(label,actions);
    return row;
  }
  async function suggest(){
    if(!batch?.model||aiRequested)return;
    aiRequested=true;
    refresh.disabled=true;
    ai.note.textContent='ИИ обрабатывает запрос и подбирает локаторы…';
    ai.list.setAttribute('aria-busy','true');
    try{
      const data=await api('/api/recording/locator-ai','POST',{token:batch.token});
      if(!active())return;
      const recovery=(batch.originalMatches??1)!==1;
      const rows=data.options.map((item,index)=>option({...item,index,token:data.token},!recovery&&index===0,true));
      ai.list.replaceChildren(...rows);
      ai.note.textContent=rows.length?(recovery?'Варианты найдены по структуре страницы. Проверь подсветку перед выбором.':'')
        :'ИИ не нашёл однозначный вариант. Попробуй ещё раз или выбери базовый локатор.';
    }catch(error){if(active())ai.note.textContent=error.message;}
    finally{ai.list.removeAttribute('aria-busy');refresh.disabled=false;}
  }
  async function loadOptions(){
    batch=null;aiRequested=false;ai.selected=base.selected=null;refresh.disabled=true;
    ai.list.replaceChildren();
    ai.note.textContent='Проверяю исходный элемент для подбора с ИИ…';
    base.note.textContent='Проверяю варианты на открытой странице…';
    base.list.replaceChildren(option({locator:original},false));
    syncSelection();
    try{
      const data=await api('/api/recording/locator-options','POST',{...original,step_title:title.value});
      if(!active())return;
      batch=data;
      const recovery=(data.originalMatches??1)!==1;
      const rows=data.options.map((item,index)=>option({...item,index,token:data.token},!recovery&&index===0));
      base.list.replaceChildren(...rows);
      if(!data.options.some(item=>sameLocator(item.locator,original))){
        base.list.prepend(option({locator:original,matches:data.originalMatches},false));
      }
      if(recovery)base.note.textContent=rows.length?'Исходный локатор не определяет один элемент. Проверь подсветку у найденных замен.'
        :'Базовых замен нет. На вкладке «ИИ» можно поискать по структуре страницы.';
      else base.note.textContent=rows.length===1?'Найден один проверенный вариант.':'';
      if(!data.model)ai.note.textContent='Для подбора выбери модель в настройках ИИ.';
      else if(showingAI&&!manualMode)await suggest();
    }catch(error){
      if(active())ai.note.textContent=base.note.textContent=error.message==='Not Found'?'Перезапусти сервер и начни новую запись для подбора локаторов.':error.message;
    }finally{refresh.disabled=false;}
  }
  loadOptions();
  return async()=>{
    if(manualMode&&typed){
      const locator=readLocator(), version=++checkVersion;
      if(!locator.value)throw Error('Введи локатор.');
      manualCheck.disabled=true;
      try{
        const answer=await api('/api/recording/check-locator','POST',locator);
        if(!active())return;
        if(version!==checkVersion)throw Error('Локатор изменился. Проверь его ещё раз.');
        showCheck(answer,count);
        if(answer.matches!==1||!answer.visible)throw Error(result.textContent);
        return locator;
      }finally{manualCheck.disabled=false;}
    }
    const item=selectedItem(), version=checkVersion;
    if(!item?.token||sameLocator(original,item.locator))return original;
    const answer=await choice(item,false);
    if(version!==checkVersion||selectedItem()!==item)throw Error('Выбор изменился. Нажми «Применить» ещё раз.');
    return answer.locator;
  };
}
async function openLiveStep(i,number){
  const raw=liveSteps[i];if(!raw||recordingState!=='recording')return;
  const pause=await pauseForStep(i);
  let version=pause?.inspector.version;
  liveDialogIndex=i;
  const s={...raw,...livePatch(raw,i)}, root=q('live-step-body');
  const apply=q('apply-live-step'), cancel=q('close-live-step'), result=q('live-step-result');
  q('live-step-heading').textContent='Шаг '+number+' · '+actions[s.action];
  root.replaceChildren();result.textContent='';apply.disabled=cancel.disabled=false;
  const input=wrappingField();input.value=s.title;input.maxLength=180;
  root.append(label('Название шага',input));
  const active=()=>liveStepDialog.open&&input.isConnected&&recordingState==='recording';
  const readFill=s.action==='fill'?fillFields(root,s,raw,{live:true,guided:Boolean(guidedState)}):null;
  if(readFill)refreshStepVariables();
  let expected;
  if(['has_text','has_value','has_url','link_destination'].includes(s.action)){
    expected=wrappingField();expected.value=s.value;expected.maxLength=2048;
    root.append(label(({has_text:'Ожидаемый текст',has_value:'Ожидаемое значение'})[s.action]||'Ожидаемый адрес',expected));
  }
  liveStepDialog.showModal();root.scrollTop=0;input.focus();
  const resolve=s.locator?liveLocatorChoices(root,s.locator,active,input):null;
  async function finish(saved){
    if(!active())return;
    apply.disabled=cancel.disabled=true;
    const checkSaved=items=>items?.[i]?.action===raw.action&&items[i].title===saved.title&&
      (!saved.locator||sameLocator(items[i].locator,saved.locator))&&
      (saved.value===undefined||items[i].value===saved.value);
    await resumeAfterStep(pause,version,active,saved,checkSaved);
    if(active()){
      liveStepDialog.close();
      if(pause)await recording();
    }
  }
  cancel.onclick=work(()=>finish(false));
  liveStepDialog.oncancel=work(()=>{if(!cancel.disabled)return finish(false);});
  apply.onclick=async()=>{
    apply.disabled=cancel.disabled=true;
    try{
      const source=readFill?.();
      const locator=resolve?await resolve():null;
      if(!active())return;
      const current=liveSteps[i];
      if(!current||current.action!==raw.action||!sameLocator(current.locator,raw.locator)||isLiveDeleted(current,i)){
        throw Error('Шаг изменился. Открой его заново.');
      }
      const patch={title:input.value.trim()||raw.title};
      if(locator)patch.locator=locator;
      if(expected)patch.value=expected.value;
      if(source){
        const updated=await api('/api/recording/fill','POST',{...source,index:i,locator:raw.locator,
          previous_variable_id:raw.variable_id,version,title:patch.title,new_locator:locator});
        version=updated.version;
        if(!active())return;
        liveEdits.delete(i);
        if(version)paintInspector({...inspector,version});
        else await recording();
      }else if(version){
        const updated=await api('/api/recording/edit-step','POST',{version,index:i,...patch});
        version=updated.version;
        if(active()&&version)paintInspector({...inspector,version});
      }else{
        updateLive(current,i,patch);
        paintLive(liveSteps,true);
      }
      await finish(patch);
    }catch(error){if(active())result.textContent=error.message;}
    finally{if(active())apply.disabled=cancel.disabled=false;}
  };
}
liveStepDialog.addEventListener('close',()=>{
  if(liveStepDialog.open)return;
  q('live-step-body').replaceChildren();
  const i=liveDialogIndex;liveDialogIndex=-1;
  if(recordingState==='recording')q('live-steps').querySelector('[data-live-edit="'+i+'"]')?.focus({preventScroll:true});
});
function paintLive(captured,force=false){
  liveSteps=captured;
  const signature=JSON.stringify(captured);
  if(!force&&liveSignature===signature)return;
  liveSignature=signature;
  const root=q('live-steps');
  root.classList.toggle('guided-steps',Boolean(guidedState));
  paintLiveCode(captured);
  if(!retainedLive(captured).length){root.replaceChildren(el('p',captured.length?'В записи нет шагов.':'Жду действий в браузере.','case-section-note'));return;}
  const columns=['№','Шаг','Локатор','Действие'];
  const {wrap,body}=table(columns,'Шаги записи');
  let number=0;
  for(const [i,raw] of captured.entries()){
    if(isLiveDeleted(raw,i))continue;
    const index=++number, s={...raw,...livePatch(raw,i)}, row=body.insertRow();
    row.insertCell().textContent=index;
    const name=el('span',s.title||actions[s.action]);name.dataset.liveName=String(i);name.title=name.textContent;
    const description=row.insertCell();
    description.append(name);
    if(s.variable_id){
      const variable=projectVariables.items().find(item=>item.id===s.variable_id);
      description.append(el('small',variable?'Переменная · '+variable.name:'Переменная проекта','live-variable-name'));
    }
    const code=el('code',locatorText(s.locator));code.title=code.textContent;
    row.insertCell().append(code);
    const edit=iconButton('Править шаг '+index,pencilPath,()=>openLiveStep(i,index),'subtle');
    edit.dataset.liveEdit=String(i);
    const remove=iconButton('Удалить шаг '+index,binPath,()=>deleteLiveStep(i,index),'subtle live-remove');
    remove.dataset.liveDelete=String(i);
    row.insertCell().append(stepActions(edit,remove));
  }
  const focused=document.activeElement?.dataset;
  const focusSelector=focused?.liveEdit!==undefined?'[data-live-edit="'+focused.liveEdit+'"]':focused?.liveDelete!==undefined?'[data-live-delete="'+focused.liveDelete+'"]':null;
  const scrollLeft=root.querySelector('.table-wrap')?.scrollLeft??0;
  root.replaceChildren(wrap);wrap.scrollLeft=scrollLeft;
  if(focusSelector)root.querySelector(focusSelector)?.focus({preventScroll:true});
}
let inspector=null,toolBusy=false;
const variableTool=q('open-fill-variable'), variablePanel=q('fill-variable');
const variableSelect=q('fill-variable-select'), insertVariable=q('insert-variable');
function closeVariablePicker(){
  variablePanel.hidden=true;
  variableTool.setAttribute('aria-expanded','false');
  variableSelect.replaceChildren();
  insertVariable.disabled=true;
}
variableTool.addEventListener('click',work(async()=>{
  if(!variablePanel.hidden){closeVariablePicker();return;}
  variableTool.setAttribute('aria-expanded','true');
  variablePanel.hidden=false;
  variableSelect.disabled=true;
  q('fill-variable-hint').textContent='Загружаю переменные…';
  await refreshStepVariables();
  if(variablePanel.hidden)return;
  variableOptions(variableSelect);
  variableSelect.disabled=!projectVariables.items().length;
  q('fill-variable-hint').textContent=variableSelect.disabled?
    'Создай переменную в разделе «Настройки → Переменные» и снова открой список.':
    'Кликни в поле на стенде. Рекордер заполнит его и запишет шаг.';
  if(!variableSelect.disabled)variableSelect.focus();
}));
variableSelect.onchange=()=>{insertVariable.disabled=!variableSelect.value;};
insertVariable.addEventListener('click',work(async()=>{
  if(toolBusy||!variableSelect.value||variablePanel.hidden)return;
  toolBusy=true;updateEditorControls();notice('');
  try{
    const {index}=await api('/api/recording/fill','POST',{variable_id:variableSelect.value});
    liveDeleted.delete(index);
    closeVariablePicker();
    await recording();
  }finally{
    toolBusy=false;updateEditorControls();
  }
}));
const toolHints={
  pick:'Выбери элемент на стенде. Локатор появится здесь без добавления шага.',
  visible:'Выбери на стенде элемент, который должен быть виден.',
  has_text:'Выбери текст на стенде. Изменить ожидаемый текст можно в шаге.',
  has_value:'Выбери на стенде поле, список или флажок для проверки.'
};
const toolButtons=[...q('capture-tools').querySelectorAll('button[data-tool]')];
function paintInspector(state){
  inspector=state;
  q('capture-tools').hidden=!state;
  q('picked-element').hidden=!state?.locator;
  const locator=state?.locator?pyLocator(state.locator):'';
  if(q('picked-locator').textContent!==locator)q('picked-locator').textContent=locator;
  const hint=state?.tool?toolHints[state.tool]+' Esc — отмена.':'';
  q('tool-hint').hidden=!hint;
  if(q('tool-hint').textContent!==hint)q('tool-hint').textContent=hint;
  for(const control of toolButtons){
    const pause=control.dataset.tool==='pause';
    control.setAttribute('aria-pressed',String(pause?Boolean(state?.paused):state?.tool===control.dataset.tool));
    if(pause){
      const text=state?.paused?'Продолжить':'Пауза';
      if(control.querySelector('span').textContent!==text){
        control.querySelector('span').textContent=text;
        control.title=state?.paused?'Продолжить запись действий':'Приостановить запись действий';
        control.querySelector('path').setAttribute('d',state?.paused?'M6 4l9 6-9 6Z':'M7 4v12M13 4v12');
      }
    }
  }
}
for(const control of toolButtons)control.addEventListener('click',work(async()=>{
  if(!inspector||toolBusy||stopping)return;
  closeVariablePicker();
  let mode=control.dataset.tool;
  if(mode==='pause')mode=inspector.paused?'record':'pause';
  else if(mode===inspector.tool)mode=inspector.paused?'pause':'record';
  toolBusy=true;updateEditorControls();notice('');
  try{
    const result=await api('/api/recording/tool','POST',{mode});
    if(recordingState==='recording')paintInspector(result.inspector);
  }finally{
    toolBusy=false;updateEditorControls();
    if(recordingState==='recording')pollRecording();
  }
}));
q('copy-locator').addEventListener('click',work(async()=>{
  await navigator.clipboard.writeText(q('picked-locator').textContent);
  notice('Локатор скопирован.');
}));
q('check-picked').addEventListener('click',work(async()=>{
  if(!inspector?.locator)return;
  const result=await api('/api/recording/check-locator','POST',inspector.locator);
  notice(result.highlighted?'Элемент подсвечен на стенде.':'Не удалось выделить один видимый элемент.',!result.highlighted);
}));
async function recoverGuided(mode){
  if(recordingState!=='recording'||guidedState?.phase!=='interrupted'||toolBusy||stopping)return;
  toolBusy=true;updateEditorControls();notice('');
  try{
    await api('/api/recording/tool','POST',{mode,version:guidedState.recovery_token});
    await recording();
  }finally{
    toolBusy=false;updateEditorControls();
  }
}
q('retry-guided').addEventListener('click',work(()=>recoverGuided('retry_guided')));
q('reopen-guided').addEventListener('click',work(()=>recoverGuided('reopen_guided')));
q('accept-guided-action').addEventListener('click',work(()=>recoverGuided('accept_guided_action')));
function updateRecorderEntry(){
  const draft=recordingState==='finished', recording=recordingState==='recording';
  const trigger=q('open-recorder');
  q('open-guided').hidden=trigger.disabled||draft||recording||recorderStarting;
  trigger.setAttribute('aria-controls',recordingState==='idle'&&projectStands.items.length>1?'record-before':'editor');
  q('choose-before').hidden=trigger.disabled||draft||recording||recorderStarting||!availableBefore().length;
  const label=draft?'Открыть черновик':recording?'Вернуться к записи':'Записать тест';
  if(trigger.textContent!==label)trigger.textContent=label;
  q('recorder-entry').classList.toggle('has-draft',draft);
  q('draft-notice').hidden=q('discard-project-draft').hidden=!draft;
  const empty=q('empty-tests');
  if(empty)empty.textContent=draft?'Тестов пока нет. Сохрани черновик, чтобы добавить тест.':
    recording?'Запись идёт. После сохранения тест появится здесь.':emptyTests;
}
function setEditorMode(mode,entry){
  editor.dataset.mode=mode;
  manuals.reset(mode==='case'?entry:null);
  q('case-condition-summary').hidden=true;
  const recordingTest=mode!=='case';
  q('edit-title').textContent=!recordingTest?'Редактор теста':
    ['draft','loading','unavailable'].includes(mode)?'Черновик теста':'Запись теста';
  q('case-url-label').textContent=recordingTest?'URL стенда':'Адрес';
  q('case-url').readOnly=['capture','loading','unavailable'].includes(mode);
  q('edit-steps').hidden=mode!=='case'&&mode!=='draft';
  q('record-state').hidden=!recordingTest;
  q('live-code').hidden=true;
  updateEditorControls();
}
function updateEditorControls(){
  updateRecorderEntry();
  const mode=editor.dataset.mode, capture=mode==='capture', legacy=recordingWorkflow!=='draft';
  const busy=editorBusy||manuals.saving()||recorderStarting||stopping||mode==='loading';
  const liveGuide=capture&&recordingState==='recording'?guidedState:null;
  const interrupted=liveGuide?.phase==='interrupted';
  const closedForEdits=interrupted||['done','stopped'].includes(liveGuide?.phase);
  q('guided-recovery').hidden=!interrupted||liveGuide?.can_retry===false;
  q('accept-guided-action').hidden=!liveGuide?.uncertain_action;
  q('reopen-guided').hidden=!liveGuide?.can_reopen;
  q('retry-guided').textContent=liveGuide?.uncertain_action?'Действие не выполнено':'Проверить страницу';
  for(const control of q('guided-recovery').querySelectorAll('button')){
    control.disabled=busy||toolBusy||liveGuide?.can_retry===false;
  }
  q('capture-steps').hidden=!capture||recordingState!=='recording'||legacy||(recordWithConditions&&!inspector);
  variableTool.hidden=Boolean(liveGuide);
  variableTool.disabled=busy||toolBusy||!inspector||inspector.paused||Boolean(inspector.tool);
  variablePanel.inert=busy||toolBusy;
  if(!variablePanel.hidden&&(!capture||liveGuide||!inspector||inspector.paused||inspector.tool))closeVariablePicker();
  for(const control of toolButtons)control.disabled=busy||toolBusy||closedForEdits;
  for(const control of q('live-steps').querySelectorAll('button'))control.disabled=busy||toolBusy||closedForEdits;
  q('close-edit').disabled=busy;
  q('delete-case').hidden=mode!=='case'||!active;
  q('delete-case').disabled=editorBusy;
  q('case-auto').disabled=q('case-manual').disabled=busy;
  q('discard-record').hidden=mode==='case'||recordingState!=='finished';
  q('discard-record').disabled=busy;
  q('start-record').hidden=mode!=='setup';
  q('stop-record').hidden=!capture;
  q('stop-record').textContent=liveGuide?.phase==='done'?'Завершить и открыть черновик':'Остановить';
  q('stop-record').disabled=!capture||recordingState!=='recording'||legacy||busy;
  q('edit-live-code').disabled=busy||toolBusy||closedForEdits||(capture&&(!inspector||recordingState!=='recording'));
  const save=q('save-edit');
  save.hidden=mode==='setup'||(capture&&Boolean(guidedState||guidedCase));
  save.disabled=save.hidden||busy||mode==='unavailable'||(mode==='draft'&&!steps.length)||
    (capture&&(legacy?recordingState!=='finished':recordingState!=='recording'||!retainedLive(liveSteps).length));
  const status=q('record-state');
  let message='';
  if(mode==='setup')message='Укажи адрес стенда, чтобы начать запись.';
  else if(mode==='loading')message='Открываю шаги записи…';
  else if(mode==='draft')message='Запись завершена. Чтобы начать новую запись, сохрани тест или удали черновик.';
  else if(mode==='unavailable')message='Не удалось открыть черновик.';
  else if(capture){
    if(recordWithConditions&&!inspector&&!stopping)message='Выполняются предусловия. Дождись начала записи.';
    else if(recorderStarting&&recordingState==='idle')message='Открываю браузер стенда…';
    else if(stopping)message=saveAfterStop?'Завершаю запись и сохраняю тест…':'Останавливаю запись…';
    else if(recordingState==='finished')message='Запись остановлена.';
    else if(inspector?.paused)message='Запись на паузе';
    else if(!legacy&&!inspector)message='Открываю браузер стенда…';
    else message=legacy?'Закрой окно стенда, чтобы закончить запись.':'Идёт запись действий на стенде';
  }
  if(guidedState && (capture||mode==='draft')){
    message=guidedState.text;
    if(guidedState.phase!=='done')message='Шаг '+guidedState.number+' · '+message;
    if(guidedState.row && guidedState.phase!=='stopped')message='Пункт '+guidedState.row+' из '+guidedState.total_rows+' · '+message;
    if(guidedState.phase==='stopped')message='Кейс остановлен · '+message;
    if(interrupted)message='Запись на паузе · '+message;
    if(capture && guidedState.phase==='pending')message+=guidedState.needs_variable?
      ' Выбери переменную в окне стенда.':' Подтвердите шаг в окне стенда.';
  }
  if(capture&&recordingRetry)message='Не удалось получить состояние записи. Повторяю запрос…';
  if(status.textContent!==message)status.textContent=message;
  status.classList.toggle('is-recording',capture&&recordingState==='recording'&&!recordingRetry&&!stopping&&!closedForEdits&&!inspector?.paused);
}
async function reviewRecording(){
  setEditorMode('loading');
  try{
    const {case:item,skipped,guided,warning}=await api('/api/recording/draft');
    if(!editor.open||editor.dataset.mode!=='loading')return;
    guidedState=guided||null;
    draftWarning=[warning,skipped?'Пропущено действий: '+skipped+'.':'',
      warning||skipped?'Проверь шаги перед сохранением.':''].filter(Boolean).join(' ');
    recordingDraft={...item,name:recordingName||item.name,steps:retainedLive(item.steps.map(describeRecordedClick))};
    edit(recordingDraft,{draft:true});
    if(saveAfterStop&&steps.length&&!draftWarning&&!guided){
      saveAfterStop=false;
      q('edit-case').requestSubmit();
    }
  }catch(error){
    if(error.name!=='AbortError')setEditorMode('unavailable');
    throw error;
  }finally{saveAfterStop=false;}
}
function pollRecording(){
  clearTimeout(polling);
  polling=setTimeout(work(()=>recording({retry:true})),700);
}
async function recording({retry=false}={}){
  if(polling){clearTimeout(polling);polling=null;}
  const read=++recordingRead;
  let state;
  try{
    state=await api('/api/recording');
  }catch(error){
    if(read!==recordingRead)return;
    if(recordingState==='recording'){
      pollRecording();
      if(retry){
        recordingRetry=true;
        updateEditorControls();
        return;
      }
    }
    throw error;
  }
  if(read!==recordingRead)return;
  recordingRetry=false;
  const {status,workflow,steps:captured}=state;
  recordingState=status;recordingWorkflow=workflow;
  if(status==='recording'){
    if(Array.isArray(captured)){
      guidedState=state.guided||null;
      if(!toolBusy&&state.inspector)paintInspector(state.inspector);
      liveSteps=captured.map(describeRecordedClick);
      recordBefore=assignedIds(state,'precondition');
      recordWithConditions=state.with_conditions??Boolean(recordBefore.length);
      if(!recordingUrl)recordingUrl=state.url||captured.find(step=>step.action==='goto')?.value||'';
      if(editor.open&&editor.dataset.mode==='capture'){
        if(recordingUrl)q('case-url').value=recordingUrl;
        paintLive(liveSteps);
      }
    }
    pollRecording();
  }else{
    stopping=false;
    if(status==='idle')resetLive();
  }
  updateEditorControls();
  if(status==='finished'&&editor.open&&editor.dataset.mode==='capture'&&workflow==='draft'){
    liveStepDialog.close();
    await reviewRecording();
  }
  return state;
}
async function stopRecording(save){
  if(stopping||recordingState!=='recording')return;
  stopping=true;saveAfterStop=save;updateEditorControls();
  try{
    await api('/api/recording/stop','POST');
    await recording();
  }catch(error){
    stopping=saveAfterStop=false;updateEditorControls();throw error;
  }
}
q('stop-record').addEventListener('click',work(()=>stopRecording(false)));
function confirmDiscardDraft(){
  if(recordingState!=='finished')return;
  openAction({
    heading:'Удалить черновик?',danger:true,
    description:'Несохранённые шаги и правки в проекте «'+currentProject().name+'» будут удалены безвозвратно. Сохранённые тесты останутся.',
    run:async()=>{
      await api('/api/recording','DELETE');
      editor.close();await recording();notice('Черновик удалён. Можно записать новый тест.');
    }
  });
}
q('discard-record').addEventListener('click',confirmDiscardDraft);
q('discard-project-draft').addEventListener('click',confirmDiscardDraft);
async function refreshProgress(reloadCases=false){
  clearTimeout(progressTimer);
  const read=++progressRead;
  try{
    const statuses=await api('/api/runs/progress');
    if(read!==progressRead)return;
    const finished=Object.keys(liveStatuses).length>0&&!Object.keys(statuses).length;
    if(finished||reloadCases)await loadCases();
    if(read!==progressRead)return;
    liveStatuses=statuses;paintCaseStatuses();selections();
  }finally{
    if(read===progressRead&&(launching===project||Object.keys(liveStatuses).length)){
      progressTimer=setTimeout(work(refreshProgress),500);
    }
  }
}
async function startRun(selection){
  if(launching)return;
  const owner=project;
  launching=owner;selections();notice('Идёт прогон и сборка отчёта.');
  const request=api('/api/runs','POST',selection);
  work(refreshProgress)();
  try{
    const run=await request;
    expandedRuns.add(run.id);
    if(location.hash==='#runs')await loadRuns();
    notice(run.error||'Прогон завершён.',Boolean(run.error));
  }finally{
    launching=false;selections();
    if(project===owner)await refreshProgress(true);
  }
}
q('start-run').addEventListener('click',work(()=>startRun({tests:[...selected]})));
q('run-folder').addEventListener('click',work(()=>startRun({folder:namedFolder()})));
function screenshotImage(runId,source){
  const img=el('img',null,'capture');img.alt='Скриншот падения';img.loading='lazy';
  img.src=artifact('/api/runs/'+runId+'/screenshot/'+source);
  return img;
}
function stepRows(steps,runId){
  if(!steps?.length)return el('p','Шагов нет.');
  const list=el('ol');
  for(const step of steps){
    const row=el('li',step.name+' · '+(step.status==='passed'?'прошёл':'упал'),step.status==='passed'?'good':'bad');
    if(step.statusDetails?.message)row.append(el('small',' '+step.statusDetails.message));
    if(step.parameters?.length){
      const params=el('dl',null,'failure-details');
      for(const param of step.parameters){
        params.append(el('dt',param.name),el('dd',param.value));
      }
      row.append(params);
    }
    for(const attachment of step.attachments||[]){
      if(attachment.type==='image/png')row.append(screenshotImage(runId,attachment.source));
    }
    if(step.steps?.length)row.append(stepRows(step.steps,runId));
    list.append(row);
  }
  return list;
}
const runPassed=run=>run.tests.length>0&&!run.error&&run.tests.every(t=>t.status==='passed');
function confirmDeleteRun(run,date){
  openAction({
    heading:'Удалить прогон от '+date+'?',
    description:'Результаты всех тестов этого прогона, HTML-отчёт, скриншоты и видео будут удалены безвозвратно. Сами тесты сохранятся.',
    danger:true,
    run:async()=>{
      await api('/api/runs/'+run.id,'DELETE');
      expandedRuns.delete(run.id);
      runs=runs.filter(item=>item.id!==run.id);
      paintRuns();
      await loadCases();
      notice('Прогон удалён.');
    }
  });
}
function paintRuns(){
  const box=q('run-list');box.replaceChildren();
  const filter=q('run-filter').value;
  const items=runs.filter(run=>filter==='all'||runPassed(run)===(filter==='passed'));
  if(!items.length){box.append(el('div',runs.length?'Нет прогонов с таким статусом.':'Прогонов пока нет. Запусти тесты, и результаты появятся здесь.','empty'));return;}
  const {wrap,body}=table(['Дата и время','Статус','Прошло / всего','Отчёт',''],'Прогоны');
  for(const run of items){
    const row=body.insertRow(), detailRow=body.insertRow(), panel=detailRow.insertCell();
    row.className='run-row';
    panel.colSpan=5;detailRow.className='run-details';detailRow.hidden=!expandedRuns.has(run.id);
    panel.id='run-detail-'+run.id;
    const date=new Date(run.date).toLocaleString('ru-RU');
    const toggle=button(date,()=>{
      detailRow.hidden=!detailRow.hidden;
      toggle.setAttribute('aria-expanded',String(!detailRow.hidden));
      if(detailRow.hidden)expandedRuns.delete(run.id);else expandedRuns.add(run.id);
    },'text-button expand');
    toggle.setAttribute('aria-label','Подробности прогона от '+date);
    toggle.setAttribute('aria-expanded',String(!detailRow.hidden));toggle.setAttribute('aria-controls',panel.id);
    row.insertCell().append(toggle);
    const ok=runPassed(run);
    row.insertCell().append(el('span',ok?'Пройден':'С ошибками','pill '+(ok?'good':'bad')));
    row.insertCell().textContent=run.tests.filter(t=>t.status==='passed').length+' / '+run.tests.length;
    const report=row.insertCell();
    if(run.report){
      const path='/api/runs/'+run.id+'/report', links=el('div',null,'row report-links');
      const open=el('a','Открыть отчёт','button subtle');
      open.href=artifact(path+'/view');open.target='_blank';open.rel='noopener noreferrer';
      const download=el('a',run.allure_template==='compact'?'Скачать HTML':'Скачать Allure HTML');download.href=artifact(path);
      links.append(open,download);report.append(links);
    }else if(run.report_error){
      const error=el('details',null,'report-error');
      error.append(el('summary','Отчёт не собран'),el('small',run.report_error));report.append(error);
    }else report.append(el('small','Недоступен'));
    const remove=iconButton('Удалить прогон от '+date,binPath,()=>confirmDeleteRun(run,date),'run-remove');
    remove.setAttribute('aria-haspopup','dialog');
    row.insertCell().append(remove);
    if(run.error)panel.append(el('p',run.error,'bad'));
    if(run.not_started)panel.append(el('p','Не запущено тестов — '+run.not_started,'bad'));
    for(const t of run.tests){
      const detail=el('details',null,'test-result');detail.append(el('summary',t.name+' · '+(t.status==='passed'?'Пройден':'Упал'),t.status==='passed'?'good':'bad'));
      if(t.preconditions.length){detail.append(el('h3','Предусловия'),stepRows(t.preconditions,run.id));}
      detail.append(el('h3','Шаги теста'),stepRows(t.steps,run.id));
      if(t.postconditions?.length)detail.append(el('h3','Постусловия'),stepRows(t.postconditions,run.id));
      if(t.error)detail.append(el('p',t.error,'bad'));
      if(t.media_error)detail.append(el('p',t.media_error,'bad'));
      if(t.video){
        const video=el('video',null,'capture-video');video.controls=true;video.preload='none';
        video.setAttribute('aria-label','Видео падения');
        video.src=artifact('/api/runs/'+run.id+'/video/'+t.video);detail.append(video);
      }
      if(t.screenshot&&!detail.querySelector('.capture'))detail.append(screenshotImage(run.id,t.screenshot));
      panel.append(detail);
    }
  }
  box.append(wrap);
}
async function loadRuns(){runs=await api('/api/runs');paintRuns();}
q('run-filter').addEventListener('change',paintRuns);
const locatorDialog=q('locator-dialog');
let locatorGeneration=0, locatorOrigin=null;
function stepUrl(list,index,baseUrl){
  const parents=[];
  let url=baseUrl;
  for(const step of list.slice(0,index)){
    if(step.action==='goto'||step.action==='has_url')url=step.value;
    else if(step.action==='switch_to_popup'){parents.push(url);url=null;}
    else if(step.action==='return_to_opener')url=parents.pop();
  }
  // An expected URL can describe another site. Only open addresses on this test's stand.
  try{return url&&new URL(url).origin===new URL(baseUrl).origin?url:null;}
  catch{return null;}
}
function sameLocator(a,b){
  if(!a||!b)return !a&&!b;
  return ['by','value','exact','name','has_text'].every(key=>(a[key]??null)===(b[key]??null))
    &&sameLocator(a.within,b.within)&&sameLocator(a.has,b.has);
}
function resetLocatorReview(){
  candidate=null;
  q('locator-options').replaceChildren();
  q('locator-review').hidden=q('locator-error').hidden=q('locator-settings').hidden=true;
  q('review-suggestion').disabled=true;
}
function locatorBusy(busy){
  q('locator-close').textContent=busy?'Остановить':'Закрыть';
  q('stabilize').disabled=q('intent').disabled=busy;
  q('request-suggestion').disabled=busy||!repairTarget?.url;
  q('locator-progress').hidden=!busy;
}
function openSuggestion(target){
  locatorOrigin=document.activeElement;locatorGeneration++;
  repairTarget=structuredClone(target);
  const saved=editor.dataset.mode==='draft'?recordingDraft:cases.find(item=>item.id===active);
  const {id,...scenario}=saved||{};
  const index=target.step_index;
  const current={...stepEdit.step,title:target.title||actions[stepEdit.step.action]};
  repairTarget.scenario={...scenario,name:q('case-name').value.trim()||'Проверка локатора',
    url:q('case-url').value.trim(),steps:[...steps.slice(0,index),current]};
  const {inherited,assigned}=effectiveConditions(saved,'precondition');
  const before=saved?.role&&saved.role!=='test'?[]:[...inherited,...assigned];
  const preparation=[];
  if(before.length)preparation.push('Предусловия: '+before.map(c=>c.name).join(', ')+'.');
  if(index)preparation.push(index===1?'Повторится шаг 1.':'Повторятся шаги 1–'+index+'.');
  if(!preparation.length)preparation.push('Откроется страница стенда.');
  else preparation.push('Эти действия могут изменить данные на стенде.');
  preparation.push('Остановка перед шагом '+(index+1)+'.');
  q('locator-plan').textContent=preparation.join(' ');
  q('locator-step').textContent='Шаг '+(target.step_index+1)+': '+target.title;
  q('locator-original').textContent=locatorText(target.locator);
  q('intent').value=target.title.slice(0,700);
  resetLocatorReview();locatorBusy(false);
  if(!target.url)showLocatorError(Error('Адрес вкладки неизвестен. Доступна стабилизация с повтором шагов.'));
  locatorDialog.showModal();q('intent').focus();
}
q('intent').addEventListener('input',resetLocatorReview);
q('locator-close').addEventListener('click',()=>locatorDialog.close());
q('locator-settings').addEventListener('click',()=>locatorDialog.close());
locatorDialog.addEventListener('close',()=>{
  if(locatorDialog.open)return;
  repairTarget?.controller?.abort();
  locatorGeneration++;repairTarget=null;candidate=null;
  if(locatorOrigin?.isConnected&&!locatorOrigin.closest('[hidden]'))locatorOrigin.focus();
  locatorOrigin=null;
});
function showLocatorError(error){
  q('locator-error').hidden=false;
  q('locator-error').textContent=error.message||'Не удалось подобрать локатор.';
  if(/модел|ключ|API/i.test(error.message||''))q('locator-settings').hidden=false;
}
q('review-suggestion').addEventListener('click',()=>{
  if(!candidate||!repairTarget)return;
  const {step_index:index,locator}=repairTarget;
  const step=stepEdit?.step;
  if(!stepDialog.open||!step||stepEdit.index!==index||!sameLocator(step.locator,locator)){
    showLocatorError(Error('Шаг изменился. Подбери локатор ещё раз.'));
    return;
  }
  step.locator=structuredClone(candidate);
  locatorDialog.close();
  addLocatorField(q('step-fields'),step,index);
  q('step-fields').querySelector('.step-suggest').focus({preventScroll:true});
});
function showStabilized(result){
  const {originalMatches:count,options}=result;
  const list=q('locator-options');
  const message=count==null?'Проверка завершена.':count===1?'Текущий локатор нашёл один видимый элемент.':
    count===0?'Текущий локатор ничего не нашёл.':'Совпадений у текущего локатора: '+count+'.';
  q('locator-match').textContent=message+' '+(options.length?'Выбери элемент. Каждый вариант проверен на странице.':
    count===1?'Других однозначных локаторов нет.':'Однозначных вариантов нет. Уточни название элемента и повтори поиск.');
  for(const item of options){
    const row=el('div',null,'locator-option'), label=el('label',null,'inline');
    const radio=el('input');radio.type='radio';radio.name='replacement';
    const description=el('span',null,'locator-description');
    const loc=item.locator;
    const roles={button:'Кнопка',heading:'Заголовок',link:'Ссылка',textbox:'Поле ввода',checkbox:'Флажок',combobox:'Список'};
    const rowName=loc.within?.has?.by==='text'?loc.within.has.value:null;
    const caption=rowName||(loc.by==='role'?(roles[loc.value]||loc.value)+(loc.name?' · '+loc.name:''):locatorKind(loc));
    description.append(el('span',caption,'locator-kind'),el('code',pyLocator(loc)),el('small',item.reason));
    label.append(radio,description);row.append(label);list.append(row);
    radio.addEventListener('change',()=>{
      candidate=loc;q('review-suggestion').disabled=false;
    });
    if(options.length===1&&!(count>1)){radio.checked=true;candidate=loc;}
  }
  q('review-suggestion').hidden=!options.length;
  q('review-suggestion').disabled=!candidate;
  q('locator-review').hidden=false;
}
function promptEditor(item){
  const form=el('form',null,'prompt-editor settings-section');
  const title=el('h2',item.title), description=el('small',item.description,'settings-description');
  title.id='prompt-'+item.key;description.id=title.id+'-description';
  form.setAttribute('aria-labelledby',title.id);
  const input=el('textarea');
  input.setAttribute('aria-labelledby',title.id);
  input.setAttribute('aria-describedby',description.id);
  input.value=item.text;input.required=true;input.maxLength=16000;input.spellcheck=false;
  input.rows=item.key==='live'?12:7;
  const status=el('small');status.setAttribute('role','status');
  const heading=el('div',null,'topline settings-heading');
  const reset=button('Вернуть исходный текст',()=>{input.value=item.default;input.scrollTop=0;update();});
  const cancel=button('Отменить',()=>{input.value=item.text;update();});
  const save=el('button','Сохранить');save.type='submit';
  const buttons=el('div',null,'row');buttons.append(cancel,save);
  const actions=el('div',null,'row settings-actions');actions.append(status,buttons);
  heading.append(title,reset);
  function update(){
    const changed=input.value!==item.text;
    save.disabled=!changed||!input.value.trim();
    cancel.disabled=!changed;reset.disabled=input.value===item.default;
    status.textContent=!input.value.trim()?'Введи текст промпта.':changed?'Есть несохранённые изменения.':
      item.text===item.default?'Используется исходный текст.':'Используется свой текст.';
  }
  input.addEventListener('input',update);
  form.addEventListener('submit',work(async()=>{
    if(save.disabled)return;
    input.readOnly=true;reset.disabled=cancel.disabled=save.disabled=true;
    try{
      const text=input.value===item.default?null:input.value;
      const saved=await api('/api/settings/prompts/'+item.key,'PUT',{text});
      item.text=saved.text;input.value=saved.text;
    }finally{input.readOnly=false;update();}
    status.textContent='Сохранено. Изменения применятся при следующем запросе.';
  }));
  form.append(heading,description,input,actions);
  update();
  return form;
}
async function loadPrompts(){
  const list=q('prompt-list');
  list.replaceChildren();
  const items=await api('/api/settings/prompts');
  list.replaceChildren(...items.map(promptEditor));
}
let discoveryRevision=0, discoveryTimer=null, discoveryTask=null;
const modelInput=q('ai-model'), modelState=q('ai-model-state'), modelList=q('ai-models');
function cancelDiscovery(){
  clearTimeout(discoveryTimer);discoveryTimer=null;discoveryTask=null;discoveryRevision++;
  q('ai-refresh').textContent='Найти модели';
  q('ai-refresh').disabled=!q('ai-url').value.trim();
  q('ai-probe').disabled=!modelInput.value.trim()||q('ai-refresh').disabled;
  modelState.textContent='';
}
function endpointFields(){
  const base_url=q('ai-url').value.trim();
  let url;
  try{url=new URL(base_url);}catch{throw Error('Укажи полный адрес API с http:// или https://.');}
  if(!['https:','http:'].includes(url.protocol)||url.username||url.password||url.search||url.hash)
    throw Error('Укажи адрес API без логина, пароля и параметров.');
  return {base_url,api_key:q('ai-key').value.trim()||null,clear_key:q('ai-clear').checked,
    verify_tls:url.protocol==='https:'&&q('ai-verify-tls').checked};
}
function showTlsOption(){
  const address=q('ai-url').value.trim(), warning=q('ai-tls-warning');
  const https=/^https:\/\//i.test(address);
  q('ai-tls-row').hidden=!https;
  warning.textContent=/^http:\/\//i.test(address)?'HTTP передаёт ключ и данные теста без шифрования. Используй только в доверенной сети.':
    https&&!q('ai-verify-tls').checked?'Без проверки сертификата при подмене сервера могут перехватить ключ и данные теста.':'';
  warning.hidden=!warning.textContent;
}
q('ai-verify-tls').addEventListener('change',()=>{
  cancelDiscovery();
  showTlsOption();
  modelState.textContent='Нажми «Найти модели» или проверь модель с новыми настройками.';
});
function discoverModels(delay=0){
  cancelDiscovery();
  modelList.replaceChildren();
  if(!q('ai-url').value.trim())return;
  const revision=discoveryRevision;
  const load=async()=>{
    const button=q('ai-refresh');
    button.disabled=true;button.textContent='Поиск…';
    modelState.textContent='Получаю список моделей…';
    try{
      const data=await api('/api/settings/ai/models','POST',endpointFields());
      if(revision!==discoveryRevision)return;
      modelList.replaceChildren(...data.models.map(name=>option(name,name)));
      if(!modelInput.value.trim())modelInput.value=data.selected||data.models[0]||'';
      modelState.textContent=!data.models.length?'Список пуст. Введи имя модели вручную.':
        !data.models.includes(modelInput.value)?'Введённого имени нет в списке. Можно проверить модель напрямую.':
        'Найдено моделей: '+data.models.length+'. Можно выбрать другую или ввести имя вручную.';
    }catch(error){
      if(revision===discoveryRevision&&error.name!=='AbortError')
        modelState.textContent=error.message+' Можно указать имя модели вручную.';
    }finally{
      if(revision===discoveryRevision){
        button.disabled=false;button.textContent='Найти модели';
        q('ai-probe').disabled=!modelInput.value.trim();
      }
    }
  };
  const start=()=>{discoveryTimer=null;discoveryTask=load();};
  if(delay)discoveryTimer=setTimeout(start,delay);
  else start();
}
modelInput.addEventListener('input',cancelDiscovery);
q('ai-refresh').addEventListener('click',()=>discoverModels());
q('ai-probe').addEventListener('click',async()=>{
  cancelDiscovery();
  const revision=discoveryRevision;
  q('ai-probe').disabled=true;
  modelState.textContent='Проверяю ответ модели…';
  try{
    await api('/api/settings/ai/probe','POST',{...endpointFields(),model:modelInput.value.trim()});
    if(revision===discoveryRevision)modelState.textContent='Модель ответила. Подключение работает.';
  }catch(error){
    if(revision===discoveryRevision&&error.name!=='AbortError')modelState.textContent=error.message;
  }finally{
    if(revision===discoveryRevision)q('ai-probe').disabled=false;
  }
});
q('ai-url').addEventListener('input',()=>{
  // A key typed for one endpoint must never follow an edited address.
  q('ai-key').value='';modelInput.value='';
  showTlsOption();
  q('ai-clear').checked=false;q('ai-key').disabled=false;
  q('ai-clear-row').hidden=true;
  q('ai-key').placeholder='Если требуется провайдером';
  discoverModels(600);
});
q('ai-key').addEventListener('input',()=>discoverModels(550));
function showProvider(){
  const local=q('ai-provider').value==='ollama';
  q('ollama-fields').hidden=!local;q('ai-connection').hidden=local;
  if(local){cancelDiscovery();q('ai-key').value='';work(loadModels)();}
  else discoverModels();
}
function revealSavedModel(){
  const list=q('ai-saved');
  const item=list.querySelector(':focus')||list.querySelector('[aria-pressed=true]');
  if(!item||list.scrollHeight<=list.clientHeight)return;
  const top=item.offsetTop-4, bottom=item.offsetTop+item.offsetHeight+4;
  if(top<list.scrollTop||bottom>list.scrollTop+list.clientHeight)list.scrollTop=top;
}
new ResizeObserver(revealSavedModel).observe(q('ai-saved'));
function paintSavedModels(data){
  const list=q('ai-saved'), models=data.saved_models||[];
  const focused=list.contains(document.activeElement);
  const items=models.map(item=>{
    const active=item.base_url===data.base_url&&item.model===data.model;
    const entry=button(null,()=>selectSavedModel(item.id),'');
    entry.setAttribute('aria-pressed',String(active));
    entry.append(el('span',item.model));
    if(active){
      const check=el('span','✓');
      check.setAttribute('aria-hidden','true');
      entry.append(check);
    }
    entry.append(el('small',item.base_url||'Ollama'));
    return entry;
  });
  list.replaceChildren(...items);
  q('ai-saved-note').textContent=items.length?'Нажми на модель, чтобы включить её для проекта.':'Сохрани подключение, чтобы модель появилась в списке.';
  if(focused)list.querySelector('[aria-pressed=true]')?.focus({preventScroll:true});
  revealSavedModel();
}
function paintConnection(data){
  paintSavedModels(data);
  q('ai-provider').disabled=false;q('ai-provider').value=data.provider;
  q('ai-state').textContent=(data.model?'Для подбора локаторов и создания ручных тестов используется модель «'+data.model+'».':
    'Выбери модель для подбора локаторов и создания ручных тестов.')+
    (data.needs_key?' Введи ключ повторно или выбери «Удалить ключ».':'');
  q('ai-url').value=data.base_url;
  q('ai-verify-tls').checked=data.verify_tls===true;
  showTlsOption();
  modelInput.value=data.base_url?data.model:'';
  q('ai-key').value='';q('ai-key').disabled=false;
  q('ai-key').placeholder=data.has_key?'Ключ задан. Можно не вводить.':'Если требуется провайдером';
  q('ai-clear').checked=false;q('ai-clear-row').hidden=!data.has_key&&!data.needs_key;
  showProvider();
}
async function loadConnection(){
  cancelDiscovery();
  q('ai-saved').replaceChildren();
  q('ai-saved-note').textContent='Загрузка моделей…';
  q('ai-provider').disabled=true;q('ai-state').textContent='';
  q('ollama-fields').hidden=q('ai-connection').hidden=true;
  try{paintConnection(await api('/api/settings/ai'));}
  catch(error){
    if(error.name==='AbortError')return;
    q('ai-saved-note').textContent='Не удалось загрузить сохранённые модели.';
    if(error.message!=='Not Found')throw error;
    q('ai-state').textContent='Для подключения нового провайдера сохрани запись и перезапусти сервер.';
    q('ai-provider').value='ollama';showProvider();
  }
}
q('ai-provider').addEventListener('change',showProvider);
async function selectSavedModel(id){
  const list=q('ai-saved');
  if(list.hasAttribute('aria-busy'))return;
  list.setAttribute('aria-busy','true');
  q('ai-editor').inert=true;
  notice('');
  cancelDiscovery();
  try{
    paintConnection(await api('/api/settings/ai/saved/'+id,'PUT'));
  }finally{
    list.removeAttribute('aria-busy');
    q('ai-editor').inert=false;
  }
}
q('ai-clear').addEventListener('change',()=>{
  q('ai-key').disabled=q('ai-clear').checked;q('ai-key').value='';
  discoverModels();
});
q('ai-connection').addEventListener('submit',work(async()=>{
  if(!modelInput.value.trim()&&discoveryTimer)discoverModels();
  const revision=discoveryRevision;
  if(!modelInput.value.trim())await discoveryTask;
  if(revision!==discoveryRevision)return;
  const model=modelInput.value.trim();
  if(!model){modelInput.focus();modelState.textContent='Введи имя модели или нажми «Найти модели».';return;}
  const saved=await api('/api/settings/ai','PUT',{...endpointFields(),model});
  if(revision!==discoveryRevision)return;
  paintConnection(saved);
  notice('Подключение сохранено для текущего проекта.');
}));
async function loadModels(){
  const data=await api('/api/ollama/models');const s=q('model-choice');
  s.replaceChildren(...data.models.map(n=>option(n,n)));
  if(data.models.includes(data.selected))s.value=data.selected;
  if(!data.models.length)s.append(option('','Нет доступных моделей'));s.disabled=!data.models.length;
  q('select-model').disabled=s.disabled;
  q('model-state').textContent=data.error||(!data.models.length?'Ollama подключена, но список установленных моделей пуст.':data.selected?'Выбрана: '+data.selected:'Выбери модель для подсказок.');
}
q('select-model').addEventListener('click',work(async()=>{await api('/api/ollama/model','PUT',{model:q('model-choice').value});await loadConnection();}));
q('refresh-model').addEventListener('click',work(loadModels));
q('suggest').addEventListener('submit',e=>e.preventDefault());
q('stabilize').addEventListener('click',()=>requestLocator(false));
q('request-suggestion').addEventListener('click',()=>requestLocator(true));
async function requestLocator(ai){
  const target=repairTarget, gen=locatorGeneration;
  if(!target||q('stabilize').disabled||(ai&&!target.url))return;
  const current=()=>locatorDialog.open&&locatorGeneration===gen&&repairTarget===target;
  resetLocatorReview();locatorBusy(true);
  target.controller=new AbortController();
  const {signal}=target.controller;
  const description=q('intent').value.trim()||target.title;
  const replay={scenario:target.scenario,step_index:target.step_index,description};
  q('locator-progress').textContent=(ai?'Модель подбирает локатор. ':'')+
    'Восстанавливаю страницу перед шагом '+(target.step_index+1)+'…';
  try {
    if(!ai){
      const out=await api('/api/locators/stabilize','POST',replay,signal);
      if(current())showStabilized(out);
      return;
    }
    const out=await api('/api/ollama/suggest','POST',{url:target.url,locator:target.locator,description,replay},signal);
    if(!current())return;
    const c=out.candidate, check=out.verification;
    if(check.matches===1&&check.visible){
      showStabilized({originalMatches:check.originalMatches,options:[
        {locator:c,reason:'Вариант ИИ. Проверь, что это нужный элемент.'}
      ]});
    }else{
      showLocatorError(Error(check.matches===null?'Не удалось проверить локатор на странице.':
        check.matches===0?'Локатор ничего не нашёл.':
        check.matches===1?'Найденный элемент скрыт.':'Найдено несколько элементов: '+check.matches+'.'));
    }
  }catch(error){if(current())showLocatorError(error);}
  finally{if(current())locatorBusy(false);}
}
const codeDialog=q('code-dialog');
const pyString=x=>JSON.stringify(String(x??''));

const pythonTokens=/(?<string>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(?<comment>#[^\n]*)|\b(?<keyword>from|import|def|try|finally|if|raise)\b|\b(?<literal>True|False|None)\b|\b(?<call>[A-Za-z_]\w*)(?=\()/g;
function renderPython(output,source){
  if(output.textContent===source)return;
  const fragment=document.createDocumentFragment();
  let end=0;
  for(const match of source.matchAll(pythonTokens)){
    const kind=Object.keys(match.groups).find(key=>match.groups[key]!==undefined);
    fragment.append(source.slice(end,match.index),el('span',match[0],'py-'+kind));
    end=match.index+match[0].length;
  }
  fragment.append(source.slice(end));
  output.replaceChildren(fragment);
}

for(const preview of document.querySelectorAll('.python-preview')){
  preview.addEventListener('keydown',event=>{
    if((event.ctrlKey||event.metaKey)&&!event.altKey&&!event.shiftKey&&event.key.toLowerCase()==='a'){
      event.preventDefault();
      const range=document.createRange(), selection=window.getSelection();
      range.selectNode(preview);
      selection.removeAllRanges();
      selection.addRange(range);
    }
  });
}

function pyLocator(l,where='page'){
  const base=l.within?pyLocator(l.within,where):where;
  const exact=l.exact===false?'False':'True';
  let call;
  if(l.by==='css')call='.locator('+pyString(l.value)+')';
  else if(l.by==='role')call='.get_by_role('+pyString(l.value)+(l.name==null?'':', name='+pyString(l.name))+', exact='+exact+')';
  else call='.get_by_'+(l.by==='alt'?'alt_text':l.by)+'('+pyString(l.value)+(l.by==='test_id'?'':', exact='+exact)+')';
  if(l.has)call+='.filter(has='+pyLocator(l.has,where)+')';
  if(l.has_text)call+='.filter(has_text='+pyString(l.has_text)+')';
  return base+call;
}
function pyStep(s,next){
  if(s.action==='switch_to_popup')return 'page = tabs.enter(page)';
  if(s.action==='return_to_opener')return 'page = tabs.back(page)';
  if(s.action==='goto')return s.wait_for_content?'open_guided_page(page, '+pyString(s.value)+')':'page.goto('+pyString(s.value)+', wait_until="domcontentloaded")';
  if(s.action==='has_url')return 'expect(page).to_have_url('+pyString(s.value)+')';
  if(s.action==='link_destination')return 'destination.check('+pyString(s.value)+')';
  const selector=pyLocator(s.locator);
  if(s.action==='click'&&next?.action==='switch_to_popup')return 'tabs.click(page, '+selector+')';
  if(s.action==='click'&&next?.action==='link_destination')return 'destination = click_and_observe(page, '+selector+')';
  if(s.wait_for_content)return 'click_and_wait_for_content(page, '+selector+')';
  if(s.action==='visible')return 'expect('+selector+').to_be_visible()';
  if(s.action==='has_text')return 'expect('+selector+').to_have_text('+pyString(s.value)+')';
  if(s.action==='nonempty_text')return 'expect_nonempty_text('+selector+')';
  if(s.action==='has_value')return 'expect('+selector+').to_have_value('+pyString(s.value)+')';
  if(s.action==='is_checked')return 'expect('+selector+').to_be_checked()';
  if(s.action==='is_unchecked')return 'expect('+selector+').not_to_be_checked()';
  const withValue=['fill','press','select_option'].includes(s.action);
  const variable=projectVariables.items().find(item=>item.id===s.variable_id);
  const arg=s.variable_id?'getpass('+pyString((variable?.name||'Переменная проекта')+': ')+')':
    s.password_token||s.has_password?'getpass("Пароль тестового аккаунта: ")':
    s.secret?'os.environ['+pyString(s.secret)+']':withValue?pyString(s.value):'';
  return selector+'.'+s.action+'('+arg+')';
}
function stepImports(scenarios){
  const imports=[];
  if(scenarios.some(item=>item.steps.some(s=>tabActions.has(s.action))))imports.push('from qa_app.tab_navigation import TabNavigation');
  for(const [action,helper] of [['click','click_and_wait_for_content'],['goto','open_guided_page']]){
    if(scenarios.some(item=>item.steps.some(s=>s.action===action&&s.wait_for_content)))imports.push('from qa_app.page_activity import '+helper);
  }
  const helpers={link_destination:'click_and_observe',nonempty_text:'expect_nonempty_text'};
  for(const [action,helper] of Object.entries(helpers)){
    if(scenarios.some(item=>item.steps.some(s=>s.action===action)))imports.push('from qa_app.execution import '+helper);
  }
  return imports;
}
function scenarioCode(entry,{includeConditions=false}={}){
  const before=[],after=[];
  if(includeConditions&&(!entry.role||entry.role==='test')){
    const pre=effectiveConditions(entry,'precondition'),post=effectiveConditions(entry,'postcondition');
    before.push(...pre.inherited,...pre.assigned);
    after.push(...post.assigned,...post.inherited);
  }
  const lines=['import os','from playwright.sync_api import expect','','','def test_recorded_scenario(page):'];
  lines.unshift(...stepImports([...before,entry,...after]));
  if([...before,entry,...after].some(item=>item.steps.some(s=>s.variable_id||s.password_token||s.has_password)))lines.unshift('from getpass import getpass');
  const emit=(scenario,indent,initialize)=>{
    if(initialize&&scenario.steps[0]?.action!=='goto')lines.push(indent+'page.goto('+pyString(scenario.url)+', wait_until="domcontentloaded")');
    const firstSwitch=scenario.steps.findIndex(step=>step.action==='switch_to_popup');
    scenario.steps.forEach((step,i)=>{
      if(i===firstSwitch-1)lines.push(indent+'tabs = TabNavigation(page)');
      lines.push(indent+'# '+step.title.replace(/[\r\n]+/g,' '));
      if(step.input_origin && step.action==='fill'){
        lines.push(indent+'if page.evaluate("location.origin") != '+pyString(step.input_origin)+':');
        lines.push(indent+'    raise RuntimeError("Проверьте адрес страницы входа")');
      }
      lines.push(indent+pyStep(step,scenario.steps[i+1]));
    });
  };
  if(after.length)lines.push('    try:');
  const indent=after.length?'        ':'    ';
  before.forEach((item,i)=>{lines.push(indent+'# Предусловие');emit(item,indent,i===0);lines.push('');});
  emit(entry,indent,!before.length);
  if(after.length){
    lines.push('    finally:');
    if(after.length>1)lines.push('        cleanup_errors = []');
    for(const item of after){
      lines.push('        # Постусловие');
      if(after.length>1)lines.push('        try:');
      emit(item,after.length>1?'            ':'        ',false);
      if(after.length>1)lines.push('        except Exception as error:','            cleanup_errors.append(error)');
    }
    if(after.length>1)lines.push('        if cleanup_errors:','            raise cleanup_errors[0]');
  }
  return lines.join('\n')+'\n';
}
const codeSource=q('code-source'), colors=q('code-colors');
let codeSession=null;
function syncColors(){
  colors.scrollLeft=codeSource.scrollLeft;
  colors.scrollTop=codeSource.scrollTop;
}
function colorSource(){
  renderPython(colors.firstElementChild,codeSource.value+'\n');
  syncColors();
}
codeSource.addEventListener('input',()=>{colorSource();q('code-error').hidden=true;});
codeSource.addEventListener('keydown',event=>{
  if(event.key!=='Enter'||event.isComposing||codeSource.readOnly)return;
  const line=codeSource.value.slice(0,codeSource.selectionStart).split('\n').pop();
  const indent=line.match(/^[ \t]*/)[0]+(line.trimEnd().endsWith(':')?'    ':'');
  if(!indent)return;
  event.preventDefault();
  codeSource.setRangeText('\n'+indent,codeSource.selectionStart,codeSource.selectionEnd,'end');
  codeSource.dispatchEvent(new Event('input'));
});
codeSource.addEventListener('scroll',syncColors);
function codeMode(editing){
  q('case-code-preview').hidden=editing;
  q('code-edit-area').hidden=!editing;
  q('edit-code').hidden=editing;
  q('apply-code').hidden=!editing;
  q('close-code').textContent=editing?'Отмена':'Закрыть';
  q('code-heading').textContent=editing?'Редактор Python':'Код теста';
  q('code-error').hidden=true;
}
function showCode(entry){
  codeSession={entry,mode:'saved'};
  codeMode(false);
  q('code-hint').textContent='Python + Playwright. Код сценария и выбранных условий.';
  renderPython(q('code-output'),scenarioCode(entry,{includeConditions:true}));
  if(!codeDialog.open)codeDialog.showModal();
  q('case-code-preview').focus();
}
function editPython(){
  const {entry,mode}=codeSession;
  const lines=['from playwright.sync_api import expect','','def test_recorded_scenario(page):'];
  lines.unshift(...stepImports([entry]));
  let protectedValue=false;
  // The parser requires stored_value for every fill that targets a protected field.
  const protectedFields=entry.steps.filter(s=>s.action==='fill'&&(s.variable_id||s.password_token||s.secret||s.input_origin));
  const firstSwitch=entry.steps.findIndex(step=>step.action==='switch_to_popup');
  entry.steps.forEach((step,i)=>{
    if(i===firstSwitch-1)lines.push('    tabs = TabNavigation(page)');
    lines.push('    # '+step.title.replace(/[\r\n]+/g,' '));
    if(step.action==='fill'&&(mode==='live'||protectedFields.some(s=>sameLocator(s.locator,step.locator)))){
      protectedValue=true;
      lines.push('    '+pyLocator(step.locator)+'.fill(stored_value('+(step.ref??i+1)+'))');
    }else lines.push('    '+pyStep(step,entry.steps[i+1]));
  });
  codeMode(true);
  q('apply-code').textContent=mode==='saved'?'Сохранить изменения':'Применить к шагам';
  q('code-hint').textContent=(mode==='live'?'Запись на паузе. ':'')+
    'Правь действия и проверки Playwright. Комментарий над командой задаёт название шага.'+
    (entry.precondition||entry.postcondition?' Условия редактируются отдельно.':'')+
    (protectedValue?' stored_value сохраняет исходное значение поля.':'');
  codeSource.value=lines.join('\n')+'\n';
  if(!codeDialog.open)codeDialog.showModal();
  codeSource.focus();codeSource.setSelectionRange(0,0);
  codeSource.scrollTop=codeSource.scrollLeft=0;
  colorSource();
}
q('edit-code').addEventListener('click',editPython);
q('edit-live-code').addEventListener('click',work(async()=>{
  if(editor.dataset.mode==='draft'){
    codeSession={entry:{...recordingDraft,url:q('case-url').value,steps},mode:'draft'};
    editPython();
    return;
  }
  if(recordingState!=='recording'||!inspector||toolBusy||stopping)return;
  const owner=project, active=()=>project===owner&&recordingState==='recording'&&!stopping;
  let pause, opened=false;
  toolBusy=true;updateEditorControls();
  try{
    pause=await pauseRecorder();
    const version=pause.inspector.version;
    const state=await recording();
    if(!active()||!editor.open||editor.dataset.mode!=='capture')return;
    // A missing snapshot keeps the last preview, but editing it would replace newer actions.
    if(!Array.isArray(state?.steps)||!state.inspector?.paused||state.inspector.version!==version)
      throw Error('Не удалось получить актуальные шаги записи. Открой редактор Python ещё раз.');
    const items=retainedLive(liveSteps.map((s,i)=>({...s,ref:i+1})));
    codeSession={entry:{url:recordingUrl,steps:items,preconditions:recordBefore},mode:'live',pause,version,active};
    editPython();
    opened=true;
  }finally{
    if(pause&&!opened)await resumeAfterStep(pause,pause.inspector.version,active);
    toolBusy=false;updateEditorControls();
  }
}));
async function exitCode(saved){
  const session=codeSession;
  codeSession=null;
  codeDialog.close();codeSource.value='';colors.firstElementChild.replaceChildren();
  if(session?.mode==='live'&&session.active()){
    await resumeAfterStep(session.pause,saved?saved.version:session.version,session.active,saved);
    if(session.active())await recording();
  }
}
function cancelCode(){
  if(q('apply-code').disabled)return;
  if(codeSession?.mode==='saved'&&!q('code-edit-area').hidden)showCode(codeSession.entry);
  else return exitCode();
}
q('close-code').addEventListener('click',work(cancelCode));
codeDialog.addEventListener('cancel',work(cancelCode));
q('apply-code').addEventListener('click',async()=>{
  const {entry,mode}=codeSession;
  const apply=q('apply-code'),error=q('code-error');
  apply.disabled=q('close-code').disabled=codeSource.readOnly=true;error.hidden=true;
  try{
    const result=await api('/api/code/steps','POST',{source:codeSource.value,url:entry.url,
      live:mode==='live',version:mode==='live'?codeSession.version:undefined,originals:mode==='live'?[]:entry.steps});
    if(mode==='saved'){
      const saved=await saveEditedFields(entry,{steps:result.steps});
      await loadCases();
      showCode(saved);
      q('code-hint').textContent='Изменения сохранены. Шаги теста обновлены.';
    }else{
      if(mode==='draft'){steps=result.steps;paintSteps();}
      else{liveEdits.clear();liveDeleted.clear();liveSignature='';}
      notice('Шаги обновлены. Для сохранения нажми «Сохранить тест».');
      await exitCode(result);
    }
  }catch(e){
    if(!codeDialog.open){notice(e.message,true);return;}
    error.textContent=e.message;error.hidden=false;
    const line=/Строка (\d+)/.exec(e.message);
    if(line){
      const lines=codeSource.value.split('\n'), index=Number(line[1])-1;
      const offset=lines.slice(0,index).reduce((n,s)=>n+s.length+1,0);
      codeSource.focus();codeSource.setSelectionRange(offset,offset+(lines[index]?.length||0));
      codeSource.scrollTop=Math.max(0,(index-3)*parseFloat(getComputedStyle(codeSource).lineHeight));
    }
  }finally{apply.disabled=q('close-code').disabled=codeSource.readOnly=false;}
});
const waitFields=[
  ['launch','Запуск браузера','Сколько ждать открытия браузера для записи или прогона.'],
  ['navigation','Загрузка страницы','Открытие стенда и шаг «Открыть страницу».'],
  ['action','Ожидание элемента','Поиск элемента и готовность к клику, вводу или выбору.'],
  ['assertion','Проверки в тесте','Ожидание видимости, текста, значения или состояния флажка.'],
  ['locator','Проверка локатора','Поиск на странице при проверке и подборе локатора.'],
  ['precondition','Шаг предусловия','Для каждого шага перед записью и прогоном, включая вход и переходы.']
];
function paintWaits(prefs){
  const fields=q('wait-fields');
  fields.replaceChildren(...waitFields.map(([key,title,description])=>{
    const row=el('div',null,'wait-setting'), text=el('div');
    const name=key+'_timeout_s', input=el('input'), caption=el('label',title), hint=el('small',description);
    input.id=key+'-timeout';input.name=name;input.type='number';
    input.required=true;input.min='1';input.max='300';input.step='1';
    input.defaultValue=prefs.wait_defaults[name];input.value=prefs[name];
    caption.htmlFor=input.id;hint.id=input.id+'-hint';
    input.setAttribute('aria-describedby',hint.id);
    text.append(caption,hint);row.append(text,input,el('span','с'));
    return row;
  }));
  q('reset-waits').disabled=false;
}
q('reset-waits').addEventListener('click',()=>{
  for(const field of q('wait-fields').querySelectorAll('input'))field.value=field.defaultValue;
  notice('Восстановлены стандартные ожидания. Нажми «Сохранить», чтобы применить их к проекту.');
});
async function loadBrowserSettings(){
  q('reset-waits').disabled=q('save-browsers').disabled=true;
  const prefs=await api('/api/settings/browsers');
  const browser=q('qa-browser');
  browser.replaceChildren(...prefs.options.map(item=>{
    const choice=option(item.id,item.name+(item.installed?'':' · не установлен'));
    choice.disabled=!item.installed;return choice;
  }));
  browser.value=prefs.browser;
  paintWaits(prefs);
  q('save-browsers').disabled=false;
  q('run-headless').checked=prefs.headless;
  q('run-video').checked=prefs.video_on_failure;
  q('run-screenshot').checked=prefs.screenshot_on_failure;
  const unavailable=prefs.options.filter(x=>!x.installed);
  q('browser-state').textContent=unavailable.length?
    'Недоступны: '+unavailable.map(x=>x.name).join(', ')+'. Установи нужные браузеры Playwright или выбери уже установленные.':'';
}
q('browser-settings').addEventListener('submit',work(async()=>{
  const waits=Object.fromEntries([...q('wait-fields').querySelectorAll('input')].map(field=>[field.name,field.valueAsNumber]));
  await api('/api/settings/browsers','PUT',{browser:q('qa-browser').value,headless:q('run-headless').checked,
    ...waits,
    video_on_failure:q('run-video').checked,screenshot_on_failure:q('run-screenshot').checked});
  notice('Настройки браузеров сохранены.');
}));
work(()=>loadProjects(localStorage.getItem(projectSettingsKey)))();
