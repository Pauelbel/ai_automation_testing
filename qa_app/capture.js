(() => {
  if (window !== window.top || window.__qaSetTool) return;
  const emit = data => window.__qaCapture?.(data)?.catch(() => {});
  const quoted = text => JSON.stringify(String(text));
  function clickRole(node) {
    if (node.hasAttribute('role')) return node.getAttribute('role');
    if (node.matches('a[href]')) return 'link';
    if (node.matches('button,input[type=button],input[type=submit],input[type=reset],input[type=image]')) return 'button';
    if (node.matches('footer')) return 'contentinfo';
    return null;
  }
  const clickable='button,a[href],[role="button"],[role="link"]';
  const clean=text=>(text||'').trim().replace(/\s+/g,' ');
  function clickCaption(node) {
    if(!node.matches(clickable))return null;
    const ids=clean(node.getAttribute('aria-labelledby'));
    const referenced=ids && ids.split(' ').map(id=>document.getElementById(id)?.textContent).join(' ');
    const label=clean(referenced)||clean(node.getAttribute('aria-label'));
    if(label)return {name:label};
    // innerText skips CSS-hidden tooltips. ARIA-hidden icons can still be rendered.
    function content(child) {
      if(child.nodeType===Node.TEXT_NODE)return child.data;
      if(child.nodeType!==Node.ELEMENT_NODE||child.matches('[hidden],[aria-hidden="true"],script,style'))return '';
      const style=getComputedStyle(child);
      if(style.display==='none'||style.visibility!=='visible')return '';
      if(child.matches('img'))return child.alt;
      return [...child.childNodes].map(content).join(' ');
    }
    const text=node.querySelector('[aria-hidden="true"],img[alt]')?content(node):node.innerText;
    const name=clean(text)||clean(node.getAttribute('title'));
    // Hover may reveal an extra copy just for the duration of the click.
    // Keep normal repeated words unless a floating child supplies the second copy.
    const repeated=name.length<=240 && name.match(/^(.+?)\s*\1$/);
    if(repeated && [...node.querySelectorAll('*')].some(child=>
      (child.getAttribute('role')==='tooltip'||['absolute','fixed'].includes(getComputedStyle(child).position))
      && clean(child.innerText)===repeated[1]))return {name:repeated[1],floating:true};
    return {name};
  }
  function locator(node,caption=clickCaption(node)) {
    const testId = node.getAttribute('data-testid');
    if (testId) return {by:'test_id',value:testId};
    if (node.id) return {by:'css',value:'#'+CSS.escape(node.id)};
    const names = [node.getAttribute('aria-label'), node.labels?.[0]?.textContent];
    const label = names.find(v=>v?.trim())?.trim();
    if (label && node.matches('input, textarea, select')) return {by:'label',value:label};
    if (caption) {
      const role=clickRole(node);
      const {name,floating}=caption;
      if (name.length && name.length<=120) {
        const href=node.getAttribute('href');
        if(floating && node.matches('a[href]') && href.length<=180 && /^(?:#[\w-]+|\/(?!\/)[\w/-]*(?:#[\w-]+)?)$/.test(href)){
          const value=(node.closest('nav')?'nav ':'')+'a[href='+quoted(href)+']';
          if(document.querySelectorAll(value).length===1)return {by:'css',value};
        }
        const matches=[...document.querySelectorAll(clickable)]
          .filter(x=>clickRole(x)===role)
          .filter(x=>{
            const other=x===node?name:clickCaption(x).name;
            return floating?other.toLowerCase().includes(name.toLowerCase()):other===name;
          });
        const byRole={by:'role',value:role,name};
        if(floating)byRole.exact=false;
        if(matches.length===1)return byRole;
        const nav=node.closest('nav:not([role]),[role="navigation"]');
        const navName=nav?.getAttribute('aria-label')?.trim();
        if(navName&&matches.filter(x=>nav.contains(x)).length===1){
          const namedNavs=[...document.querySelectorAll('nav:not([role]),[role="navigation"]')]
            .filter(x=>x.getAttribute('aria-label')?.trim()===navName);
          if(namedNavs.length===1)return {...byRole,within:{by:'role',value:'navigation',name:navName}};
        }
      }
    }
    const name=node.getAttribute('name');
    if (name) {
      const value=node.localName+'[name='+quoted(name)+']';
      if(document.querySelectorAll(value).length===1)return {by:'css',value};
    }
    const parts=[];
    for (let x=node; x && x!==document.body; x=x.parentElement) {
      if (x.id) {parts.unshift('#'+CSS.escape(x.id));break;}
      const n=[...(x.parentElement?.children||[])].filter(y=>y.localName===x.localName).indexOf(x)+1;
      parts.unshift(x.localName+':nth-of-type('+n+')');
    }
    return {by:'css',value:parts.join(' > ')||'body'};
  }
  function sensitive(node) {
    const hints=[node.name,node.id,node.autocomplete,node.placeholder,node.getAttribute('aria-label'),node.labels?.[0]?.textContent].join(' ');
    if(/one-time-code|otp|token|secret|api.?key|credit.?card|cc-number|cc-csc/i.test(hints))return 'omit';
    if(node.type==='password'||/pass(word|wd)?|парол|pwd/i.test(hints))return 'password';
    return null;
  }
  function publish(action,node,value,secret,send=emit) {
    try {
      const field=node.matches('input,textarea,select');
      const caption=clickCaption(node);
      const name=caption?caption.name:[node.getAttribute('aria-label'),node.labels?.[0]?.textContent,
        node.getAttribute('alt'),node.getAttribute('title'),
        field?node.getAttribute('placeholder'):node.textContent,
        node.getAttribute('name'),node.id]
        .find(v=>v?.trim());
      const targetName=name?.trim().replace(/\s+/g,' ').slice(0,100);
      const credential=action==='fill'&&(node.type==='email'||node.form?.querySelector('input[type=password]')!=null||
        /username|login|логин|email|e-mail/i.test([node.name,node.id,node.autocomplete,targetName].join(' ')));
      const optionLabel=action==='select_option'?clean(node.selectedOptions[0]?.label).slice(0,55):undefined;
      send({action,locator:locator(node,caption),value,secret,credential,targetName,targetRole:clickRole(node),optionLabel});
    }catch { /* non-HTML or disappearing elements */ }
  }
  const controls='button,a[href],input,textarea,select,label,[role="button"],[role="link"]';
  const toolNames={pick:'Локатор', visible:'Видимость', has_text:'Текст', has_value:'Значение'};
  let tool=null, overlay, border, tip, hovered, pressed, guidedPick, toolResult;
  const targetSize=new ResizeObserver(refreshPreview);
  function setTool(mode, onPick=null, onResult=null) {
    targetSize.disconnect();
    overlay?.remove();
    hovered=pressed=null;
    guidedPick=onPick;
    toolResult=onResult;
    tool=Object.hasOwn(toolNames,mode)?mode:null;
    if(!tool)return;
    overlay=document.createElement('qa-picker-overlay');
    overlay.style.cssText='all:initial!important;display:block!important;position:fixed!important;inset:0!important;width:100%!important;height:100%!important;pointer-events:none!important;z-index:2147483647!important';
    if(guidedPick||toolResult)overlay.style.setProperty('pointer-events','auto','important');
    const root=overlay.attachShadow({mode:'closed'});
    border=document.createElement('div');
    border.style.cssText='position:fixed;box-sizing:border-box;border:3px solid #ffd400;box-shadow:0 0 0 1px #544600;border-radius:4px;pointer-events:none';
    tip=document.createElement('div');
    tip.style.cssText='position:fixed;left:12px;top:12px;max-width:min(480px,85vw);padding:6px 10px;border-radius:6px;background:#252525;color:white;font:13px/1.4 system-ui;overflow-wrap:anywhere;pointer-events:none';
    root.append(border,tip);
    ((guidedPick||toolResult) && document.querySelector('dialog:modal') || document.documentElement).append(overlay);
    if(overlay.showPopover){
      overlay.popover='manual';
      overlay.showPopover();
    }
    tip.textContent=toolNames[tool]+' · Выбери элемент · Esc — отмена';
    border.hidden=true;
  }
  window.__qaSetTool=setTool;
  let dispatchGuard=null;
  window.__qaGuideTools={locator, sensitive, setTool, guard:check=>{dispatchGuard=check;}};
  // Register before stand handlers. A page can change between actionability checks
  // and the browser dispatching the actual click or keystroke.
  for(const type of ['pointerdown','mousedown','pointerup','mouseup','click','keydown','beforeinput']){
    window.addEventListener(type,event=>{
      if(dispatchGuard && !dispatchGuard())consume(event);
    },true);
  }
  for(const type of ['dblclick','auxclick','contextmenu','dragstart','keyup']){
    window.addEventListener(type,event=>{if(guidedPick||toolResult)consume(event);},true);
  }
  function pickTarget(event){
    if(!guidedPick&&!toolResult)return target(event.target);
    const node=document.elementsFromPoint(event.clientX,event.clientY).find(el=>el!==overlay);
    return node && !node.matches('iframe,frame,html,body') ? target(node) : null;
  }
  function target(node) {
    if(tool==='has_text')return node;
    const control=node.closest(controls);
    return (tool==='has_value' && control?.control)||control||node;
  }
  function preview(node) {
    if(node!==hovered){
      targetSize.disconnect();
      hovered=node;
      targetSize.observe(node);
    }
    const rect=node.getBoundingClientRect();
    border.hidden=false;
    Object.assign(border.style,{left:rect.left-5+'px',top:rect.top-5+'px',width:rect.width+10+'px',height:rect.height+10+'px'});
    const l=locator(node);
    tip.textContent=toolNames[tool]+' · '+[l.by,l.value,l.name].filter(Boolean).join(' ').slice(0,140)+' · Esc';
    tip.style.left=Math.max(4,Math.min(rect.left,innerWidth-tip.offsetWidth-8))+'px';
    tip.style.top=(rect.top>tip.offsetHeight+14?rect.top-tip.offsetHeight-10:Math.min(rect.bottom+10,innerHeight-tip.offsetHeight-4))+'px';
  }
  window.addEventListener('pointermove',e=>{
    if(tool && e.target instanceof Element){
      const node=pickTarget(e);
      if(node && node!==hovered)preview(node);
    }
  },true);
  function refreshPreview(){
    if(!tool||!hovered)return;
    if(hovered.getClientRects().length)preview(hovered);
    else{
      targetSize.disconnect();
      hovered=null;
      border.hidden=true;
      tip.textContent=toolNames[tool]+' · Выбери элемент · Esc — отмена';
      tip.style.left=tip.style.top='12px';
    }
  }
  window.addEventListener('scroll',refreshPreview,true);
  window.addEventListener('resize',refreshPreview);
  function consume(e){e.preventDefault();e.stopImmediatePropagation();}
  for(const type of ['pointerdown','pointerup','mousedown','mouseup']){
    window.addEventListener(type,e=>{
      if(!tool)return;
      // A native click toggles a checkbox before click listeners run, then rolls back on preventDefault.
      if(type==='pointerdown'&&e.target instanceof Element){
        const node=pickTarget(e);
        pressed=node && {node,checked:node.checked};
      }
      consume(e);
    },true);
  }
  window.addEventListener('keydown',e=>{
    if(!tool)return;
    consume(e);
    if(e.key==='Escape'){
      if(guidedPick)guidedPick(null);
      else {const send=toolResult||emit;setTool(null);send({action:'cancel'});}
    }
  },true);
  window.addEventListener('click',e=>{
    if(!tool||!e.isTrusted||!(e.target instanceof Element))return;
    consume(e);
    const node=pickTarget(e);
    if(guidedPick){if(node)guidedPick(node.control||node);return;}
    if(!node)return;
    let action=tool,value;
    if(tool==='has_text'){
      value=(node.textContent||'').trim().replace(/\s+/g,' ');
      if(!value||value.length>2048||node.matches('input,textarea,select')){
        tip.textContent='Выбери элемент с текстом до 2048 символов · Esc';
        return;
      }
    }
    if(tool==='has_value'){
      if(!node.matches('input,textarea,select:not([multiple])')||sensitive(node)||node.type==='file'){
        tip.textContent='Выбери обычное поле, список или флажок · Esc';
        return;
      }
      if(node.matches('input[type=checkbox],input[type=radio]')){
        const checked=pressed?.node===node?pressed.checked:node.checked;
        action=checked?'is_checked':'is_unchecked';
      }
      else value=node.value;
      if(value?.length>2048){tip.textContent='Значение длиннее 2048 символов · Esc';return;}
    }
    const send=toolResult||emit;
    setTool(null);
    publish(action,node,value,undefined,send);
  },true);
  function input(e) {
    if(tool||!e.isTrusted||!(e.target instanceof Element))return;
    const node=e.target;
    if(node.matches('textarea, input:not([type]), input[type=text], input[type=search], input[type=email], input[type=url], input[type=tel], input[type=password], input[type=number]')) {
      const kind=sensitive(node);
      publish('fill',node,kind==='omit'?null:node.value,Boolean(kind));
    }
  }
  document.addEventListener('input',input,true);
  document.addEventListener('change',e=>{
    if(tool||!e.isTrusted||!(e.target instanceof Element))return;
    const node=e.target;
    if(node.matches('input[type=checkbox], input[type=radio]'))publish(node.checked?'check':'uncheck',node);
    else if(node.matches('select:not([multiple])')&&!sensitive(node))publish('select_option',node,node.value);
  },true);
  document.addEventListener('click',e=>{
    if(!e.isTrusted||!(e.target instanceof Element))return;
    const control=e.target.closest(controls);
    if(control?.matches('input:not([type=button]):not([type=submit]):not([type=reset]):not([type=image]),textarea,select,label'))return;
    publish('click',control||e.target);
  },true);
  document.addEventListener('keydown',e=>{
    if(e.isTrusted&&e.key==='Enter'&&e.target instanceof HTMLInputElement&&e.target.form)publish('press',e.target);
  },true);
})();
