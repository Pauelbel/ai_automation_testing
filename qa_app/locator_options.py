"""Build and verify locator alternatives in the active recorder page."""
import json
import re
from uuid import uuid4

from playwright.sync_api import Error as BrowserError

from .execution import locate, wait_for_target
from .schema import Locator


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
  const label = attr('aria-label') || clean(node.labels?.[0]?.textContent);
  const text = node.matches('input,select,textarea,[contenteditable]') || node.isContentEditable
    ? '' : clean(node.innerText);
  const nav = node.closest('nav,[role="navigation"]');
  const region = node.parentElement?.closest('header,main,footer,aside,form,dialog');
  const href = node.getAttribute('href') || '';
  return {tag, role, label, text, title:attr('title'), alt:attr('alt'), placeholder:attr('placeholder'),
    id:node.id && CSS.escape(node.id).slice(0,180), testId:attr('data-testid'), name:attr('name'),
    href:/^(?:#[\w-]+|\/(?!\/)[\w/-]*(?:#[\w-]+)?)$/.test(href) ? href.slice(0,180) : '',
    nav:nav && clean(nav.getAttribute('aria-label')), region:region?.localName};
}"""


DOM_CONTEXT = r"""target => {
  const clean = value => (value || '').trim().replace(/\s+/g,' ').slice(0,100);
  const allowed = ['id','role','name','type','class','data-testid','data-test','data-qa',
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
    if value.startswith("#") and stable_id(value[1:]):
        return 2
    if value.startswith("xpath=") and anchored_xpath(value[6:]):
        return 5
    if re.search(r"\[(?:data-testid|data-qa|data-test|name|href|aria-label)=", value):
        return 4 if not locator.within else 6
    return 7


def candidates(info, original):
    tag = info["tag"]
    role = info.get("role")
    name = info["label"] or info["alt"] or info["text"] or info["title"]
    if info["testId"]:
        yield Locator(by="test_id", value=info["testId"]), "Специальный атрибут для тестов. Не зависит от текста и вёрстки."
    if original.within and original.within.value == "navigation":
        yield original, "Область меню отличает ссылку от одноимённых элементов до перехода."
    if tag=="a" and info["nav"] is not None and info["href"]:
        path = json.dumps(info["href"], ensure_ascii=False)
        yield Locator(by="css", value=f"nav a[href={path}]"), "Ищет адрес в меню. Не зависит от текста ссылки и её позиции."
    if role and name:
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
    scopes = []
    if info["nav"] is not None:
        scopes.append(Locator(by="role", value="navigation", name=info["nav"] or None))
    if info.get("region"):
        scopes.append(Locator(by="css", value=info["region"]))
    if role and name:
        for scope in scopes:
            yield Locator(by="role", value=role, name=name, within=scope), "Область поиска отличает элемент от одноимённых в других разделах."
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


def match_state(page, locator, element):
    return locate(page, locator).evaluate_all(
        "(nodes, target) => ({count:nodes.length, same:nodes.length===1 && nodes[0]===target && target.isConnected})",
        element,
    )


class LiveOptions:
    """Keep only the most recent selection, bound to its actual DOM node."""
    def __init__(self):
        self.element = None
        self.token = None
        self.options = []
        self.generated = []
        self.generated_token = None
        self.original = None

    def loses_scope(self, locator):
        # A click can remove other links with the same name from the page.
        original = self.original
        if not original.within or original.within.value != "navigation" or locator.within:
            return False
        if locator.by == "role":
            return locator.value == original.value and locator.name == original.name
        if locator.by == "text":
            return locator.value == original.name
        return locator.by == "css" and bool(re.fullmatch(r'(?:a|xpath=//(?:a|\*))?\[@?href=[^\]]+\]', locator.value))

    def collect(self, page, original, *, timeout_s=0, cancelled=None):
        self.original = original
        self.token = None
        self.generated = []
        self.generated_token = None
        if self.element is not None:
            self.element.dispose()
            self.element = None
        target = locate(page, original)
        wait_for_target(target, timeout_s, cancelled)
        count = target.count()
        if not count:
            raise ValueError("Элемент не найден. Вернись на страницу этого шага и повтори подбор.")
        if count != 1:
            raise ValueError("Найдено несколько элементов. Нужен однозначный исходный локатор.")
        self.element = target.element_handle(timeout=600)
        if not self.element.is_visible():
            raise ValueError("Элемент скрыт. Открой его на стенде и повтори подбор.")
        info = self.element.evaluate(ELEMENT_INFO)
        self.options = []
        seen = set()
        for locator, reason in sorted(candidates(info, original), key=lambda pair: stability(pair[0])):
            if len(self.options)==4 and original.model_dump_json() not in seen and locator != original:
                continue
            key = locator.model_dump_json()
            if key in seen or self.loses_scope(locator):
                continue
            seen.add(key)
            try:
                state = match_state(page, locator, self.element)
                if not state["same"]:
                    continue
            except BrowserError:
                continue
            self.options.append({"locator":locator.model_dump(exclude_none=True), "reason":reason, "matches":state["count"]})
            if len(self.options) == 5:
                break
        if not self.options or not self.element.is_visible():
            raise ValueError("Элемент изменился. Повтори подбор на открытой странице.")
        self.token = uuid4().hex
        return {"token":self.token, "options":self.options}

    def inspect(self, token):
        if not self.token or token != self.token or not self.element.is_visible():
            raise ValueError("Элемент изменился. Обнови варианты.")
        context = self.element.evaluate(DOM_CONTEXT)
        if self.original.within:
            context["recordedScope"] = self.original.within.model_dump(exclude_none=True)
        return context

    def verify_proposals(self, page, token, proposals):
        if not self.token or token != self.token or not self.element.is_visible():
            raise ValueError("Подбор устарел. Обнови варианты.")
        verified, rejected = [], []
        for proposal in proposals:
            try:
                locator = Locator.model_validate(proposal["locator"])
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
                state = match_state(page, locator, self.element)
                if not state["same"]:
                    rejected.append({"locator":proposal["locator"], "matches":state["count"], "sameTarget":False})
                    continue
            except (BrowserError, ValueError):
                rejected.append({"locator":proposal["locator"], "invalid":True})
                continue
            if any(item["locator"] == proposal["locator"] for item in verified):
                continue
            verified.append({**proposal, "matches":state["count"]})
        verified.sort(key=lambda item: stability(Locator.model_validate(item["locator"])))
        verified = verified[:3]
        self.generated = verified
        self.generated_token = uuid4().hex
        return {"token":self.generated_token, "options":verified, "rejected":rejected}

    def check_choice(self, page, token, index, *, timeout_s=0, cancelled=None):
        items = self.generated if token == self.generated_token else self.options
        if not token or token not in (self.token,self.generated_token) or not 0 <= index < len(items):
            raise ValueError("Подбор устарел. Обнови варианты.")
        item = items[index]["locator"]
        try:
            locator = Locator.model_validate(item)
            if timeout_s:
                wait_for_target(locate(page, locator), timeout_s, cancelled)
            state = match_state(page, locator, self.element)
            valid = state["same"] and self.element.is_visible()
            return (item if valid else None), state["count"]
        except BrowserError as exc:
            raise ValueError("Страница изменилась. Обнови варианты перед выбором локатора.") from exc

    def resolve(self, page, token, index, **lookup):
        item, _ = self.check_choice(page, token, index, **lookup)
        if item is None:
            raise ValueError("Страница изменилась. Обнови варианты перед выбором локатора.")
        return item
