// This object stays in the worker as a Playwright JSHandle for this document.
() => {
  const {locator, sensitive, setTool, guard} = window.__qaGuideTools;
  const fields = 'input,textarea,select,option,[contenteditable]';
  const controls = 'button,a[href],input,textarea,select,[role],h1,h2,h3,h4,p,output,li,summary,label,td,span,div';
  const landmarks = [
    ['breadcrumb', '[id*="breadcrumb" i],[class*="breadcrumb" i],[aria-label*="breadcrumb" i],[aria-label*="хлебн" i]'],
    ['footer','footer,[role=contentinfo]'], ['sidebar','aside,[role=complementary],#sidebar,.sidebar'],
    ['header','header,[role=banner]'], ['navigation','nav,[role=navigation]'],
    ['main','main,article,[role=main],#main,#content']
  ];
  let nodes = [], picked, scope, rejected;
  const currentScope = () => [...document.querySelectorAll('dialog[open],[role=dialog],[aria-modal=true]')]
    .filter(node => node.getClientRects().length && getComputedStyle(node).visibility === 'visible').at(-1) || document;

  function describe(node) {
    if (!node?.isConnected || node.ownerDocument !== document || !scope.contains(node) || node.isContentEditable ||
        node.closest('iframe,script,style,[hidden],[inert],[aria-hidden=true]') ||
        node.matches('input[type=hidden],input[type=file],option') || sensitive(node) ||
        !node.getClientRects().length || getComputedStyle(node).visibility !== 'visible') return null;
    const field = node.matches('input,textarea,select');
    if (field && (node.type === 'email' || node.form?.querySelector('input[type=password]') ||
        /user.?name|login|логин|email/i.test([node.name,node.id,node.autocomplete].join(' ')))) return null;
    const labelNode = node.labels?.[0];
    const link = node.matches('a[href]') && /^https?:$/.test(node.protocol) && !node.username && !node.password;
    const caption = (node.getAttribute('aria-label') || (labelNode && !labelNode.querySelector(fields) && labelNode.innerText) ||
      node.getAttribute('placeholder') || (!field && !node.querySelector(fields) && node.innerText) ||
      node.getAttribute('title') || (link && node.hostname) || node.id || node.name || '').trim().replace(/\s+/g,' ');
    const kind = node.getAttribute('role') || (node.localName === 'input' ? 'input:' + node.type : node.localName);
    const info = {label:caption.slice(0,140), kind:link ? 'link' : kind};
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
  function scan() {
    nodes = [];
    scope = currentScope();
    const result = [];
    for (const node of scope.querySelectorAll(controls)) {
      if (node.matches('div:not([role]),span:not([role])') && node.childElementCount) continue;
      const info = describe(node);
      if (!info || (!info.label && node.matches('div,span'))) continue;
      const id = nodes.push({node, signature:identity(node)}) - 1;
      result.push({id,...info});
      if (result.length === 160) break;
    }
    return result;
  }
  return {
    scan, describe, identity, sameScope: () => currentScope() === scope, entry: id => nodes[id],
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
