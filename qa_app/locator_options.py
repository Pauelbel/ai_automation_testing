"""Build and verify locator alternatives in the active recorder page."""
import json
import re
from uuid import uuid4

from playwright.sync_api import Error as BrowserError

from .execution import locate, wait_for_target
from .schema import Locator


def highlight_target(page, target):
    page.bring_to_front()
    target.scroll_into_view_if_needed(timeout=1200)
    target.highlight(style="box-sizing: border-box; border: 3px solid #ffd400; background: transparent;"
                           "box-shadow: 0 0 0 1px #544600; pointer-events: none;")


# Read only selector metadata. Never collect form values, HTML, cookies or URL parameters.
ELEMENT_INFO = r"""node => {
  const clean = s => (s || '').trim().replace(/\s+/g,' ').slice(0,180);
  const attr = name => clean(node.getAttribute(name));
  const tag = node.localName;
  const roles = {a:'link',button:'button',textarea:'textbox',select:'combobox',img:'img',
    h1:'heading',h2:'heading',h3:'heading',h4:'heading',h5:'heading',h6:'heading'};
  const input = {checkbox:'checkbox',radio:'radio',button:'button',submit:'button',search:'searchbox',
    text:'textbox',email:'textbox',tel:'textbox',url:'textbox',number:'spinbutton'};
  const role = attr('role') || (tag==='input' ? input[node.type] : roles[tag]);
  const labelText = el => {
    if (!el || el.isContentEditable || el.matches('input,textarea,select')) return '';
    const copy = el.cloneNode(true);
    copy.querySelectorAll('input,textarea,select,[contenteditable],script,style').forEach(child=>child.remove());
    return clean(copy.textContent);
  };
  const referenced = attr('aria-labelledby').split(' ').filter(Boolean)
    .map(id=>labelText(node.ownerDocument.getElementById(id))).join(' ');
  const label = clean(referenced) || attr('aria-label') || labelText(node.labels?.[0]);
  const text = node.matches('input,select,textarea,[contenteditable]') || node.isContentEditable ||
    node.querySelector('input,textarea,select,[contenteditable]')
    ? '' : clean(node.innerText);
  const nav = node.closest('nav,[role="navigation"]');
  const region = node.parentElement?.closest('header,main,footer,aside,form,dialog');
  const href = node.getAttribute('href') || '';
  const attributes = {};
  for (const key of ['data-qa','data-test','data-cy']){
    const value=node.getAttribute(key);
    if(value?.trim() && value.length<=180)attributes[key]=value;
  }
  return {tag, role, label, text, title:attr('title'), alt:attr('alt'), placeholder:attr('placeholder'),
    id:node.id && CSS.escape(node.id).slice(0,180), testId:attr('data-testid'), attributes, name:attr('name'),
    href:/^(?:#[\w-]+|\/(?!\/)[\w/-]*(?:#[\w-]+)?)$/.test(href) ? href.slice(0,180) : '',
    nav:nav && clean(nav.getAttribute('aria-label')), region:region?.localName};
}"""


PARENT_ANCHOR = r"""node => {
  for(let parent=node.parentElement; parent && parent!==document.body; parent=parent.parentElement){
    for(const key of ['data-testid','data-qa','data-test','data-cy','id']){
      const value=parent.getAttribute(key);
      if(!value?.trim() || value.length>180)continue;
      if(document.querySelectorAll('['+key+'='+CSS.escape(value)+']').length===1)return [key,value];
    }
  }
}"""


DOM_CONTEXT = r"""target => {
  const clean = value => (value || '').trim().replace(/\s+/g,' ').slice(0,100);
  const allowed = ['id','role','name','type','class','data-testid','data-test','data-qa','data-cy',
                   'aria-label','aria-labelledby','title','alt','placeholder','for'];
  const visible = el => el && !el.matches('script,style,template,noscript,[hidden],input[type=hidden]');
  function describe(el, withText=false) {
    const result = {tag:el.localName};
    for(const key of allowed) {
      const value=clean(el.getAttribute(key));
      if(value)result[key]=value;
    }
    const href=el.getAttribute('href');
    if(href && /^(?:#[\w-]+|\/(?!\/)[\w/-]*(?:#[\w-]+)?)$/.test(href))result.href=href.slice(0,100);
    if(withText && !el.isContentEditable && !el.matches('input,textarea,select,option') &&
       !el.querySelector('input,textarea,select,[contenteditable]'))result.text=clean(el.innerText);
    return result;
  }
  const ancestors=[];
  for(let p=target.parentElement;p && ancestors.length<7;p=p.parentElement)ancestors.unshift(describe(p));
  const siblings=[];
  for(const key of ['previousElementSibling','nextElementSibling']){
    let p=target[key];
    for(let n=0;p && n<3;n++,p=p[key])if(visible(p))siblings.push(describe(p,true));
  }
  const landmarks=Array.from(document.querySelectorAll('header,nav,main,aside,footer,form,dialog,[role=navigation]'))
    .filter(visible).slice(0,12).map(el=>describe(el));
  const children=Array.from(target.children).filter(visible).slice(0,6).map(el=>describe(el,true));
  const focus=describe(target,true);
  const similar=[];
  for(const el of Array.from(document.getElementsByTagName(target.localName)).slice(0,300)){
    if(el===target || !visible(el))continue;
    const sameText=focus.text && clean(el.textContent)===focus.text;
    const sameLabel=focus['aria-label'] && el.getAttribute('aria-label')===focus['aria-label'];
    if(!sameText && !sameLabel)continue;
    const region=el.parentElement?.closest('header,nav,main,aside,footer,form,dialog,[role=navigation]');
    similar.push({element:describe(el,true),region:region && describe(region)});
    if(similar.length===5)break;
  }
  return {landmarks,ancestors,target:focus,children,siblings,similar};
}"""


def stable_id(value):
    return bool(re.fullmatch(r"[A-Za-z_][\w-]*", value) and
                not re.search(r"\d{4,}|[0-9a-f]{8,}|^(?:radix|headlessui|react-select)-", value, re.I))


def anchored_xpath(value):
    """Allow short attribute lookups only, never a positional DOM path."""
    match = re.fullmatch(
        r"""//(?:(?:nav|header|main|form|footer)//)?(?:[a-z][\w-]*|\*)\[@(id|name|data-testid|data-qa|data-test|aria-label|href)=(['"])([^'"\n]+)\2\]""",
        value,
    )
    if not match or ">>" in value:
        return False
    attr, _, anchor = match.groups()
    if attr == "id":
        return stable_id(anchor)
    if attr == "href":
        return bool(re.fullmatch(r"#[\w-]+|/(?!/)[\w/-]*(?:#[\w-]+)?", anchor))
    return True


def stability(locator):
    """Prefer explicit contracts and accessible names to DOM structure."""
    if locator.by == "test_id":
        return 0
    if (locator.by == "role" and locator.name) or locator.by == "label":
        return 1
    if locator.by in ("alt", "placeholder", "title"):
        return 3
    if locator.by != "css":
        return 6
    value = locator.value
    if re.fullmatch(r'\[(?:data-testid|data-qa|data-test|data-cy)="(?:[^"\\]|\\.)*"\]', value):
        return 0
    if value.startswith("#") and stable_id(value[1:]):
        return 2
    if value.startswith("xpath=") and anchored_xpath(value[6:]):
        return 5
    if re.search(r":(?:nth-|first-|last-)", value):
        return 7
    if re.search(r"\[(?:data-testid|data-qa|data-test|data-cy|name|href|aria-label)=", value):
        return 4 if not locator.within else 6
    return 7


def candidates(info, original, *, recovering=False):
    tag = info["tag"]
    role = info.get("role")
    name = info["label"] or info["alt"] or info["text"] or info["title"]
    if info["testId"]:
        yield Locator(by="test_id", value=info["testId"]), "Специальный атрибут для тестов. Не зависит от текста и вёрстки."
    for attr, value in info["attributes"].items():
        selector = f'[{attr}={json.dumps(value, ensure_ascii=False)}]'
        yield Locator(by="css", value=selector), f"Атрибут {attr} не зависит от текста и положения элемента."
    if original.within and original.within.value == "navigation":
        yield original, "Область меню отличает ссылку от одноимённых элементов до перехода."
    if tag=="a" and info["nav"] is not None and info["href"]:
        path = json.dumps(info["href"], ensure_ascii=False)
        yield Locator(by="css", value=f"nav a[href={path}]"), "Ищет адрес в меню. Не зависит от текста ссылки и её позиции."
    if role and name:
        # Older recordings could include the tooltip twice. This is only a hypothesis:
        # Playwright still has to resolve the shorter name to this exact node.
        if recovering and original.by == "role" and original.name:
            repeated = re.fullmatch(r"(.+?)\s*\1", original.name.strip())
            if repeated:
                yield Locator(by="role", value=role, name=repeated[1], within=original.within), \
                    "Имя без повторяющейся подсказки. Проверь подсветку элемента."
        by_role = Locator(by="role", value=role, name=name)
        yield by_role, "Роль и доступное имя сохраняются при перестановке элементов."
    if info["label"]:
        yield Locator(by="label", value=info["label"]), "Связан с подписью поля, не зависит от его положения."
    if stable_id(info["id"]):
        yield Locator(by="css", value="#"+info["id"]), "Идентификатор элемента не зависит от соседних узлов."
    for attr, value in (("id",info["id"]), ("name",info["name"]), ("href",info["href"]), ("data-testid",info["testId"])):
        if not value:
            continue
        prefix = "//nav" if attr=="href" and info["nav"] is not None else ""
        xpath = f'{prefix}//{tag}[@{attr}="{value}"]'
        if anchored_xpath(xpath):
            yield Locator(by="css",value="xpath="+xpath), f"Короткий XPath по атрибуту {attr}, без привязки к позиции."
    scopes = [original.within] if original.within else []
    if parent := info.get("parentAnchor"):
        key, value = parent
        if key == "id":
            if stable_id(value):
                scopes.append(Locator(by="css", value="#" + value))
        else:
            scopes.append(Locator(by="css", value=f'[{key}={json.dumps(value, ensure_ascii=False)}]'))
    if info["nav"] is not None:
        scopes.append(Locator(by="role", value="navigation", name=info["nav"] or None))
    if info.get("region"):
        scopes.append(Locator(by="css", value=info["region"]))
    if role and name:
        for scope in scopes:
            yield Locator(by="role", value=role, name=name, within=scope), "Область поиска отличает элемент от одноимённых в других разделах."
    if info["label"]:
        for scope in scopes:
            yield Locator(by="label", value=info["label"], within=scope), "Подпись поля в выбранной области страницы."
    for key in ("name","href"):
        if info[key] and re.fullmatch(r"[a-z][a-z0-9-]*", tag):
            css = tag+"["+key+"="+json.dumps(info[key], ensure_ascii=False)+"]"
            yield Locator(by="css", value=css), "Зависит от атрибута "+key+", но не от порядка элементов."
            for scope in scopes:
                yield Locator(by="css", value=css, within=scope), "Привязан к разделу страницы и атрибуту "+key+"."
    for key in ("alt","placeholder","title","text"):
        if info[key]:
            yield Locator(by=key, value=info[key]), "Потребует обновления при изменении текста или языка."
    if info["text"]:
        for scope in scopes:
            yield Locator(by="text", value=info["text"], within=scope), "Зависит от текста и раздела страницы."
    yield original, "Текущий локатор шага. Совпадение проверено на открытой странице."


# Rank in the browser so that unrelated page text and form contents stay there.
# Keep handles to the actual nodes, not positions in a list that may change.
SEARCH_NODES = r"""([nodes, hint]) => {
  const describe = (""" + ELEMENT_INFO + r""");
  const fold = text => (text || '').toLowerCase().replace(/\s+/g,'');
  const wanted = fold(hint.name);
  const ranked = [];
  for (const [index,node] of nodes.entries()) {
    const rect = node.getBoundingClientRect();
    if (node.closest('[hidden],[aria-hidden=true],[contenteditable]') ||
        node.matches('input[type=hidden],input[type=password]') || !rect.width || !rect.height ||
        getComputedStyle(node).visibility !== 'visible') continue;
    const info = describe(node);
    const names = [info.label,info.text,info.alt,info.title,info.placeholder,info.testId,info.id,info.name,
                   ...Object.values(info.attributes)];
    let rank = 0;
    for (const value of names.map(fold).filter(Boolean)) {
      if (value === wanted) rank = 3;
      else if (value + value === wanted) rank = Math.max(rank,2);
      else if (wanted.length >= 3 && value.length >= 3 &&
               (value.includes(wanted) || wanted.includes(value))) rank = Math.max(rank,1);
    }
    // A site may turn a link into a button. Require an exact label in that case.
    if (['button','link'].includes(hint.role) && info.role !== hint.role && rank < 2) continue;
    ranked.push({index,rank});
  }
  ranked.sort((a,b) => b.rank - a.rank);
  const best = ranked[0]?.rank || 0;
  const picks = best ? ranked.filter(item => item.rank === best) : ranked;
  return {rank:best, indices:picks.slice(0, 16).map(item=>item.index)};
}"""


def search_nodes(page, original, step_title, matches=None, *, prefer_hint=False):
    name = original.name if original.by == "role" else original.value
    quoted = re.search("«([^»]+)»", step_title)
    if prefer_hint or original.by == "css" or not name or (original.by == "test_id" and quoted):
        name = quoted[1] if quoted else step_title
    if not name:
        return {}, [], 0
    hint = {"name":name[:180]}
    if original.by == "role":
        hint["role"] = original.value
    scope = locate(page, original.within) if original.within else page
    if matches is not None:
        pool = matches
    elif original.by == "role":
        pool = scope.get_by_role(original.value)
        if original.value in ("link","button"):
            other = "button" if original.value == "link" else "link"
            pool = pool.or_(scope.get_by_role(other))
    else:
        pool = scope.locator('a[href],button,input,textarea,select,label,[role],[data-testid],'
                             '[data-qa],[data-test],[data-cy],h1,h2,h3')
    nodes = pool.element_handles()
    targets = []
    try:
        result = page.evaluate(SEARCH_NODES, [nodes, hint])
        targets = [nodes[i] for i in result["indices"]]
    finally:
        for node in nodes:
            if node not in targets:
                node.dispose()
    return hint, targets, result["rank"]


BRANCH_CONTEXT = r"""node => {
  const container = 'article,li,tr,section,fieldset,form,dialog,.card,[role=article],[role=row],[role=listitem],[role=group]';
  const headings = 'h1,h2,h3,h4,h5,h6,[role=heading],legend,th[scope=row],[role=rowheader]';
  const path = [];
  for(let el=node; el && el!==document.body && path.length<8; el=el.parentElement){
    const part = {tag:el.localName};
    for(const key of ['role','id','class','data-testid','data-qa','data-test','data-cy','aria-label']){
      const value=el.getAttribute(key);
      if(value)part[key]=value.slice(0,100);
    }
    path.unshift(part);
    if(el===node)continue;
    const scoped = el.matches(container);
    const header = scoped ? el.querySelector(headings) :
      el.querySelector(':scope > :is('+headings+')');
    if(!scoped && !header)continue;
    const branch = {path};
    if(header && (!scoped || header.closest(container)===el) && header.checkVisibility() &&
       !header.closest('[hidden],[aria-hidden=true],[contenteditable]') &&
       !header.querySelector('input,textarea,select,[contenteditable]')){
      branch.heading=(header.innerText || '').trim().replace(/\s+/g,' ').slice(0,100);
    }
    return branch;
  }
  return {path};
}"""


def match_state(page, locator, targets, *, compare=False):
    return locate(page, locator).evaluate_all("""(nodes, {targets, compare}) => {
        const state = {count:nodes.length,
            index:nodes.length===1 && nodes[0].isConnected ? targets.indexOf(nodes[0]) : -1};
        if(compare && nodes.length>1){
            const describe = (""" + BRANCH_CONTEXT + """);
            const visible = n=>n.checkVisibility({visibilityProperty:true}) && n.getClientRects().length;
            const target = targets.find(n=>nodes.includes(n) && visible(n));
            const sample = target ? [target] : [];
            for(const node of nodes){
                if(node!==target && visible(node))sample.push(node);
                if(sample.length===4)break;
            }
            state.matchingBranches=sample.map(n=>({...describe(n),candidateIndex:targets.indexOf(n)}));
        }
        return state;
    }""", {"targets":targets, "compare":compare})


class LiveOptions:
    """Keep only the most recent selection, bound to its actual DOM node."""
    def __init__(self):
        self.targets = []
        self.search = {}
        self.token = None
        self.options = []
        self.generated = []
        self.generated_token = None
        self.original = None
        self.protected_inputs = ()

    def exposes_input(self, locator):
        # A site can copy a username or password into its title, labels or other attributes.
        if not self.protected_inputs:
            return False
        values = (locator.name, locator.has_text, locator.value if locator.by != "role" else None)
        if any(secret in text for text in values if text for secret in self.protected_inputs):
            return True
        return any(self.exposes_input(child) for child in (locator.within, locator.has) if child)

    def loses_scope(self, locator):
        # A click can remove other controls with the same name from the page.
        original = self.original
        if not original.within or locator.within:
            return False
        if locator.by in ("role", "text", "label"):
            if self.search:
                return True
            caption = locator.name if locator.by == "role" else locator.value
            previous = original.name if original.by == "role" else original.value
            return caption == previous
        if original.within.value != "navigation":
            return False
        return locator.by == "css" and bool(re.fullmatch(r'(?:a|xpath=//(?:a|\*))?\[@?href=[^\]]+\]', locator.value))

    def collect(self, page, original, *, timeout_s=0, cancelled=None, step_title="", protected_inputs=()):
        for element in self.targets:
            element.dispose()
        self.targets = []
        self.search = {}
        self.options = []
        self.original = original
        self.protected_inputs = tuple(value for value in protected_inputs if len(value) >= 3)
        self.step_title = step_title
        self.token = None
        self.generated = []
        self.generated_token = None
        target = locate(page, original)
        wait_for_target(target, timeout_s, cancelled)
        count = target.count()
        if count == 1:
            element = target.element_handle(timeout=600)
            self.targets = [element]
            if not element.is_visible():
                raise ValueError("Элемент скрыт. Открой его на стенде и повтори подбор.")
            self.options = self._basic_options(page, 0)
            if not self.options or not element.is_visible():
                raise ValueError("Элемент изменился. Повтори подбор на открытой странице.")
        else:
            self.search, self.targets, rank = search_nodes(page, original, step_title, target if count else None)
            if not self.targets:
                raise ValueError(f"Совпадений: {count}. Нет подходящих видимых элементов. Вернись к шагу и обнови поиск.")
            if rank or count:
                for index in range(len(self.targets)):
                    self.options.extend(self._basic_options(page, index))
                    if len(self.options) == 5:
                        break
        self.token = uuid4().hex
        return {"token":self.token, "options":self._public(self.options), "originalMatches":count}

    @staticmethod
    def _public(items):
        return [{k:v for k,v in item.items() if not k.startswith("_")} for item in items]

    def _basic_options(self, page, index):
        original = self.original
        info = self.targets[index].evaluate(ELEMENT_INFO)
        info["parentAnchor"] = self.targets[index].evaluate(PARENT_ANCHOR)
        items = []
        seen = set()
        choices = candidates(info, original, recovering=bool(self.search))
        for locator, reason in sorted(choices, key=lambda pair: stability(pair[0])):
            if self.search and locator == original:
                continue
            if not self.search and len(items)==4 and original.model_dump_json() not in seen and locator != original:
                continue
            key = locator.model_dump_json()
            if key in seen or self.loses_scope(locator) or self.exposes_input(locator):
                continue
            seen.add(key)
            try:
                state = match_state(page, locator, self.targets)
                if state["index"] != index:
                    continue
            except BrowserError:
                continue
            items.append({"locator":locator.model_dump(exclude_none=True), "reason":reason,
                          "matches":state["count"], "_target":index, "_from_dom":locator is not original})
            if len(items) == 5 or len(self.targets) > 1:
                break
        return items

    def inspect(self, token):
        if not self.token or token != self.token or not any(t.is_visible() for t in self.targets):
            raise ValueError("Элемент изменился. Обнови варианты.")
        if self.search:
            candidates = []
            for index, target in enumerate(self.targets):
                if target.is_visible():
                    item = target.evaluate(ELEMENT_INFO)
                    item["candidateIndex"] = index
                    if len(self.targets) > 1:
                        item["branch"] = target.evaluate(BRANCH_CONTEXT)
                    candidates.append(item)
            context = {"search":self.search, "candidates":candidates}
            if self.options and len(self.targets) == 1:
                context.update(self.targets[0].evaluate(DOM_CONTEXT))
        else:
            context = self.targets[0].evaluate(DOM_CONTEXT)
            context["target"]["label"] = self.targets[0].evaluate(ELEMENT_INFO)["label"]
        context["stepTitle"] = self.step_title
        # A user-entered CSS expression can contain arbitrary attribute values.
        # Share CSS derived from the recorder's selector metadata.
        context["basicLocators"] = [item["locator"] for item in self.options
                                    if item["_from_dom"] or item["locator"]["by"] != "css"]
        if self.original.within:
            context["recordedScope"] = self.original.within.model_dump(exclude_none=True)
        return context

    def verify_proposals(self, page, token, proposals):
        if not self.token or token != self.token or not any(t.is_visible() for t in self.targets):
            raise ValueError("Подбор устарел. Обнови варианты.")
        verified, rejected = [], []
        for proposal in proposals:
            try:
                locator = Locator.model_validate(proposal["locator"])
                if self.exposes_input(locator):
                    continue
                for part in (locator, locator.within):
                    if part and part.by == "css":
                        value = part.value
                        if (re.search(r":(?:nth-|first-|last-)", value) or
                            (value.startswith("#") and not stable_id(value[1:])) or
                            (value.startswith("xpath=") and not anchored_xpath(value[6:]))):
                            raise ValueError("Нестабильный селектор")
                if self.loses_scope(locator):
                    rejected.append({"locator":proposal["locator"], "needsRecordedScope":True})
                    continue
                state = match_state(page, locator, self.targets, compare=True)
                if state["index"] < 0 or not self.targets[state["index"]].is_visible():
                    failure = {"locator":proposal["locator"], "matches":state["count"], "sameTarget":False}
                    if "matchingBranches" in state:
                        failure["matchingBranches"] = state["matchingBranches"]
                    rejected.append(failure)
                    continue
            except (BrowserError, ValueError):
                rejected.append({"locator":proposal["locator"], "invalid":True})
                continue
            if any(item["locator"] == proposal["locator"] for item in verified):
                continue
            verified.append({**proposal, "matches":state["count"], "_target":state["index"]})
        verified.sort(key=lambda item: stability(Locator.model_validate(item["locator"])))
        verified = verified[:3]
        self.generated = verified
        self.generated_token = uuid4().hex
        return {"token":self.generated_token, "options":self._public(verified), "rejected":rejected}

    def check_choice(self, page, token, index, *, timeout_s=0, cancelled=None):
        items = self.generated if token == self.generated_token else self.options
        if not token or token not in (self.token,self.generated_token) or not 0 <= index < len(items):
            raise ValueError("Подбор устарел. Обнови варианты.")
        item = items[index]["locator"]
        try:
            locator = Locator.model_validate(item)
            if timeout_s:
                wait_for_target(locate(page, locator), timeout_s, cancelled)
            state = match_state(page, locator, self.targets)
            target_index = items[index]["_target"]
            valid = state["index"] == target_index and self.targets[target_index].is_visible()
            return (item if valid else None), state["count"]
        except BrowserError as exc:
            raise ValueError("Страница изменилась. Обнови варианты перед выбором локатора.") from exc

    def resolve(self, page, token, index, **lookup):
        item, _ = self.check_choice(page, token, index, **lookup)
        if item is None:
            raise ValueError("Страница изменилась. Обнови варианты перед выбором локатора.")
        return item
