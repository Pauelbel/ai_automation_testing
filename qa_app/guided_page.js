// This object stays in the worker as a Playwright JSHandle for this document.
allowLogin => {
  const {locator, sensitive, setTool, guard} = window.__qaGuideTools;
  const fields = 'input,textarea,select,option,[contenteditable]';
  const controls = 'button,a[href],input,textarea,select,[role],h1,h2,h3,h4,p,output,li,summary,label,td,span,div';
  const landmarks = [
    ['breadcrumb', '[id*="breadcrumb" i],[class*="breadcrumb" i],[aria-label*="breadcrumb" i],[aria-label*="хлебн" i]'],
    ['footer','footer,[role=contentinfo]'], ['sidebar','aside,[role=complementary],#sidebar,.sidebar'],
    ['header','header,[role=banner]'], ['navigation','nav,[role=navigation]'],
    ['main','main,article,[role=main],#main,#content']
  ];
  let nodes = [], snapshot, picked, scope, rejected;
  const currentScope = () => [...document.querySelectorAll('dialog[open],[role=dialog],[aria-modal=true]')]
    .filter(node => node.getClientRects().length && getComputedStyle(node).visibility === 'visible').at(-1) || document;

  function describe(node) {
    if (!node?.isConnected || node.ownerDocument !== document || !scope.contains(node) || node.isContentEditable ||
        node.closest('qa-guide-panel,iframe,script,style,[hidden],[inert],[aria-hidden=true]') ||
        node.matches('input[type=hidden],input[type=file],option') ||
        !node.getClientRects().length || getComputedStyle(node).visibility !== 'visible') return null;
    const field = node.matches('input,textarea,select');
    const sensitivity = sensitive(node);
    if (sensitivity && !(allowLogin && field && sensitivity === 'password')) return null;
    const login = field && (node.type === 'email' || node.form?.querySelector('input[type=password]') ||
        /user.?name|login|логин|email/i.test([node.name,node.id,node.autocomplete].join(' ')));
    if (login && !allowLogin) return null;
    const labelNode = node.labels?.[0];
    const link = node.matches('a[href]') && /^https?:$/.test(node.protocol) && !node.username && !node.password;
    const caption = (node.getAttribute('aria-label') || (labelNode && !labelNode.querySelector(fields) && labelNode.innerText) ||
      node.getAttribute('placeholder') || (!field && !node.querySelector(fields) && node.innerText) ||
      node.getAttribute('title') || (link && node.hostname) || node.id || node.name || '').trim().replace(/\s+/g,' ');
    const kind = node.getAttribute('role') || (node.localName === 'input' ? 'input:' + node.type : node.localName);
    const info = {label:caption.slice(0,140), kind:link ? 'link' : kind};
    if (sensitivity === 'password') info.credential = 'password';
    else if (login) info.credential = 'login';
    if (link) info.host = node.hostname;
    if (caption.length > 140) info.truncated = true;
    const region = landmarks.find(([,selector]) => node.closest(selector));
    if (region) info.region = region[0];
    return info;
  }
  function identity(node) {
    const info = describe(node);
    return info && JSON.stringify([info,locator(node),node.closest('a[href]')?.href,node.closest('a[href]')?.target,node.type,
      node.getAttribute('formaction'),node.form?.action, node.closest('dialog,[role=dialog]')?.id]);
  }
  function collect(entries) {
    const result = [];
    for (const node of scope.querySelectorAll(controls)) {
      if (node.matches('div:not([role]),span:not([role])') && node.childElementCount) continue;
      const info = describe(node);
      if (!info || (!info.label && node.matches('div,span'))) continue;
      const id = result.length;
      if (entries) entries.push({node, signature:identity(node)});
      result.push({id,...info});
      if (result.length === 160) break;
    }
    return result;
  }
  function scan() {
    scope = currentScope();
    nodes = [];
    const result = collect(nodes);
    snapshot = JSON.stringify(result);
    return result;
  }
  return {
    mountPanel({id, position}) {
      const el = document.createElement('iframe');
      el.dataset.qaGuide=id;
      el.title='По шагам с ИИ'; el.setAttribute('sandbox','allow-scripts');
      // The sandboxed initial about:blank document already has a head and body.
      // Build the controls in that document without passing HTML to a Trusted Types sink.
      const host = document.createElement('qa-guide-panel');
      host.style.cssText='position:fixed!important;bottom:8px;right:8px;width:min(400px,95vw);--guide-height:88px;height:var(--guide-height);z-index:2147483647;border-radius:10px;background:white;box-shadow:0 0 12px 2px rgb(59 130 246 / 38%)';
      el.style.cssText='display:block;width:100%;height:100%;border:0;border-radius:inherit';
      // Capture the pointer in the outer document so a fast drag can cross the iframe boundary.
      const grip = document.createElement('div');
      grip.tabIndex=0;
      grip.title='Перетащите панель или перемещайте её стрелками';
      grip.setAttribute('aria-label',grip.title);
      grip.setAttribute('role','group');
      grip.style.cssText='position:absolute;inset:0 0 auto;height:var(--grip-height,30px);cursor:grab;touch-action:none;user-select:none;border-radius:10px';
      host.append(el,grip);
      (document.querySelector('dialog:modal') || document.documentElement).append(host);
      function place(x,y) {
        host.style.right=host.style.bottom='auto';
        host.style.left='clamp(0px,'+x+'px,calc(100vw - min(400px,95vw)))';
        host.style.top='clamp(0px,'+y+'px,calc(100vh - var(--guide-height)))';
        el.dataset.moved='true';
      }
      if (position) place(position[0],position[1]);
      let drag;
      // The grip lives on the stand; keep its gestures out of delegated page handlers.
      for (const type of ['pointerdown','pointermove','pointerup','mousedown','mousemove','mouseup','click','dblclick']) {
        grip.addEventListener(type, event => event.stopPropagation());
      }
      grip.onpointerdown = e => {
        if (!e.isTrusted || e.button!==0 || drag) return;
        const rect=host.getBoundingClientRect();
        drag={id:e.pointerId,x:e.clientX-rect.left,y:e.clientY-rect.top};
        grip.setPointerCapture(e.pointerId);
        el.style.pointerEvents='none';
        grip.style.cursor='grabbing';
      };
      grip.onpointermove = e => {
        if (e.isTrusted && drag?.id===e.pointerId) place(e.clientX-drag.x,e.clientY-drag.y);
      };
      grip.onlostpointercapture = () => {
        drag=null;
        el.style.pointerEvents='';
        grip.style.cursor='grab';
      };
      grip.onkeydown = e => {
        const delta={ArrowLeft:[-16,0],ArrowRight:[16,0],ArrowUp:[0,-16],ArrowDown:[0,16]}[e.key];
        if (!e.isTrusted || !delta) return;
        e.preventDefault();
        e.stopPropagation();
        const rect=host.getBoundingClientRect();
        place(rect.left+delta[0],rect.top+delta[1]);
      };
      return el;
    },
    scan, describe, identity, sameScope: () => currentScope() === scope, entry: id => nodes[id],
    sameContent: () => currentScope() === scope && JSON.stringify(collect(null)) === snapshot,
    sample() {
      const current = collect(null), next = JSON.stringify(current);
      const stable = current.length > 0 && next === snapshot;
      snapshot = next;
      return stable;
    },
    arm({node,signature,url}) {
      rejected = false;
      guard(() => {
        try {
          const current = locator(node);
          const selector = current.by === 'css' ? current.value :
            current.by === 'test_id' ? '[data-testid='+CSS.escape(current.value)+']' : null;
          if (location.href !== url || currentScope() !== scope || identity(node) !== signature ||
              (selector && document.querySelectorAll(selector).length !== 1)) rejected = true;
        } catch { rejected = true; }
        return !rejected;
      });
    },
    disarm() {guard(null);return rejected;},
    pick() {
      picked = undefined;
      setTool('pick', node => { if (picked === undefined) picked = node; });
    },
    picked: () => picked === undefined ? false : picked === null ? 'cancel' : true,
    selection: () => ({node:picked, signature:identity(picked)}),
    locator, endPick: () => setTool(null)
  };
}
