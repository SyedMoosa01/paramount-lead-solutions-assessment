"""Provider-neutral inquiry discovery. Keep one validated form and its exact controls.
No submission is performed here. Only known test identity fields are filled.
"""

import asyncio
import logging
import re
import time
import uuid
import hashlib
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlsplit, parse_qs, urljoin
from weakref import WeakKeyDictionary
from playwright.async_api import Page, Frame
from .config import Identity, TEST_MESSAGE
from .util import normalized_text
from .browser import with_dom

LOG = logging.getLogger(__name__)
PROHIBITED_RE = re.compile(
    r"\b(password|social security|ssn|date of birth|dob|income|employer|employment|driver.?s? licen[cs]e|credit application|financ(?:ing|e) application|apply for financing|trade[ -]?in (?:value|appraisal)|login|log in|sign in|search inventory)\b",
    re.I,
)
CTA_RE = re.compile(
    r"\b(?:check (?:vehicle )?availability|confirm availability|(?:is|still) available|(?:get|request|unlock|see|view) (?:your |our |the |today.?s )?(?:e[ -]?price|internet price|(?:sale |best |special |dealer(?:[’']s)? )?price|pricing|(?:a )?quote|(?:more |additional )?info(?:rmation)?|offer)|contact (?:us|dealer|seller|sales)|email (?:us|dealer)|ask (?:us |a )?question|(?:send|leave) (?:a )?message|inquir(?:e|y|ies)|message (?:the )?dealer|(?:i.?m|i am) interested|express interest|interested in this vehicle|more information)\b",
    re.I,
)
# Short, observed CTA wording plus a small compositional grammar for brand-specific prices.
# The evidence catalog is shipped alongside the patch. Candidate != confirmed form.
CTA_VARIANT_RE = re.compile(
    r"\b(?:i want it|get (?:the )?out (?:the )?door price|inquire now|ask (?:us )?a question|ask about this vehicle|request (?:more )?info(?:rmation)?|get more info(?:rmation)?|(?:check|confirm|verify) (?:vehicle )?availability|check price (?:&|and) availability|check if (?:this vehicle is )?available|is this (?:vehicle|car) available|request (?:vehicle )?details|get vehicle information|request vehicle information|ask about this car|(?:get|request|unlock) (?:an? )?vehicle quote|(?:get|request|unlock) (?:(?:the|your|my|our|a) )?(?:(?:best|instant|internet|dealer|special|today(?:['’]s)?|vip|sale|exclusive|lowest|discounted|online|personalized) ){0,3}(?:e\s*price|price(?: quote)?|pricing|quote)|(?:request|get) your [a-z0-9]+(?: [a-z0-9]+)? price|unlock [a-z0-9]+ price|vehicle interest|talk to sales|contact (?:a )?salesperson|message us|request (?:a )?callback)\b",
    re.I,
)
# Generic sales/contact openers need independent evidence inside the resulting form.
GENERIC_CONTACT_RE = re.compile(
    r"\b(?:contact (?:us|dealer|seller|sales(?: team)?|(?:a )?salesperson)|email (?:us|dealer)|talk to sales|message us|message (?:the )?dealer|(?:send|leave) (?:a )?message|request (?:a )?callback|get in touch)\b",
    re.I,
)
VEHICLE_FORM_PURPOSE_RE = re.compile(
    r"\b(?:(?:this|selected|requested) (?:vehicle|car)|vehicle (?:availability|inquiry|interest|quote|details|information|pricing)|(?:check|confirm|verify) (?:vehicle )?availability|check price (?:&|and) availability|check if (?:this vehicle is )?available|(?:get|request|unlock) (?:[a-z0-9'’]+ ){0,5}(?:e ?price|price|pricing|quote)|out (?:the )?door price)\b",
    re.I,
)
GENERIC_CONTACT_ROUTE_RE = re.compile(
    r"(?:^|/)(?:contact(?:[-_]?us)?|contact[-_]?form|general[-_]?inquiry)(?:[./]|$)",
    re.I,
)

# Ambiguous calls to action require explicit inquiry evidence in the destination/target.
AMBIGUOUS_CTA_RE = re.compile(
    r"^(?:get it|get started|claim offer|get offer|unlock your savings|contact|continue|learn more|more info)[.! ]*$",
    re.I,
)
CTA_TARGET_RE = re.compile(
    r"\b(?:vehicle interest|vehicle inquiry|vehicle lead|inquiry form|lead form|(?:request|more) info(?:rmation)?|(?:check|confirm) availability|e\s*price|price quote|contact sales|contact form|quote form|availability form|best price|instant price)\b",
    re.I,
)

CTA_BAD_RE = re.compile(
    r"\b(?:financ(?:e|ing)|credit|apply|trade[ -]?in|payment|calculator|value your|chat|text us|call(?: us| now)?|directions|share|print|save|compare|favorite|test drive|schedule|reservation|reserve|buy now|purchase|deposit|subscribe|newsletter|privacy|terms|careers|about us)\b",
    re.I,
)
MARK = 'data-di-lead-field'
SCOPE = 'data-di-lead-scope'
ACTION = 'data-di-lead-action'


def words(value):
    value = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', str(value or ''))
    return normalized_text(re.sub(r'[_\-]+', ' ', value))


def classify_field(
    autocomplete='',
    input_type='',
    name='',
    field_id='',
    label='',
    placeholder='',
    aria_label='',
):
    ac = words(autocomplete).split()
    for token, kind in [
        ('given name', 'first_name'),
        ('family name', 'last_name'),
        ('postal code', 'zip'),
        ('name', 'name'),
        ('email', 'email'),
        ('tel', 'phone'),
    ]:
        if ' '.join(ac).endswith(token) and (
            len(ac) == len(token.split()) or ' '.join(ac).endswith(' ' + token)
        ):
            return kind
    for raw in (label, aria_label, name, field_id, placeholder):
        text = words(raw)
        text = re.sub(
            r'\s*[(\[]?\s*(?:required|optional)\s*[)\]]?\s*$', '', text
        ).strip(' *:')
        if not text:
            continue
        if re.search(r'\b(?:first and last name|first & last name|full name)\b', text):
            return 'name'
        if re.search(r'\b(first\s*name|fname|given\s*name|first)\b', text):
            return 'first_name'
        if re.search(r'\b(last\s*name|lname|family\s*name|surname|last)\b', text):
            return 'last_name'
        if re.search(r'(?:e\s*mail|emailaddress)', text):
            return 'email'
        if re.search(
            r'\b(?:phone|mobile|telephone|tel|cell|contact number)\b|phonenumber', text
        ):
            return 'phone'
        if re.search(r'\b(?:zip|postal)(?:\s*code)?\b|zipcode', text):
            return 'zip'
        if re.search(
            r'\b(?:comments?|message|questions?|inquiry|enquiry|remarks)\b', text
        ):
            return 'message'
        if (
            re.search(
                r'\b(?:full\s*name|your name|customer\s*name|contact\s*name)\b', text
            )
            or text.strip(' *:') == 'name'
        ):
            return 'name'
    if input_type.lower() in ('email', 'tel'):
        return 'email' if input_type.lower() == 'email' else 'phone'
    return 'unknown'


def lead_form_allowed(container_text):
    text = words(container_text)
    return (
        not PROHIBITED_RE.search(text)
        and not re.search(r'\b(?:newsletter|subscribe)\b', text)
        and bool(
            re.search(r'e\s*mail|@|phone|mobile', text)
            and re.search(r'name|message|comment|question|phone|mobile|<textarea', text)
        )
    )


def transaction_flow(url, context=''):
    """Reject actual commerce workflows, not a mere occurrence of 'price'."""
    try:
        u = urlsplit(url)
        keys = {words(k).replace(' ', '') for k in parse_qs(u.query)}
        route = words(unquote(u.path))
    except ValueError:
        return True
    if 'dealtype' in keys and re.search(
        r'(?:^|/)express(?:/|$)|(?:^|/)checkout(?:/|$)', u.path, re.I
    ):
        return True
    if re.search(
        r'\b(?:checkout|shopping cart|complete purchase|place order|payment details)\b',
        route,
    ):
        return True
    return bool(
        re.search(
            r'\b(?:start (?:your |the )?(?:purchase|checkout)|complete (?:your |the )?purchase|pay (?:a |your )?deposit|select (?:your |a )?(?:payment|financing) method)\b',
            words(context),
        )
    )


def cta_signal_allowed(text, href='', aria='', metadata=''):
    label = words(' '.join((text, aria))).replace('’', "'")
    meta = words(metadata)
    # Ignore inert javascript placeholder links, not executable JS destinations.
    if re.match(r'^javascript:', href.strip(), re.I):
        if not re.fullmatch(r'javascript:\s*(?:void\s*\(\s*0\s*\)|void\s+0)?\s*;?', href.strip(), re.I):
            return False
        href = ''
    if re.search(r'\.pdf(?:$|[?#])', href, re.I):
        return False
    try:
        u = urlsplit(href)
        if u.scheme and u.scheme.lower() not in ('http', 'https'):
            return False
        route = words(unquote(u.path + ' ' + u.fragment))
    except ValueError:
        return False
    # A normal opening click must never be an actual purchase, credit
    # application, checkout, or other prohibited action.
    if transaction_flow(href, label) or CTA_BAD_RE.search(label) or CTA_BAD_RE.search(route):
        return False
    hard = re.compile(
        r'\b(?:checkout|place order|complete purchase|add to cart|pay deposit|'
        r'credit application|finance application|financing application|'
        r'apply for (?:credit|financing)|pre approved|pre qualify|prequalify|'
        r'credit score|voucher|coupon|sweepstakes|service appointment|'
        r'price drop alert|newsletter|subscribe|payment calculator)\b', re.I
    )
    if hard.search(label + ' ' + route) or hard.search(meta):
        return False
    if re.search(r'\b(?:view|see) (?:the )?price (?:details|breakdown)\b', label):
        return False
    # This is a candidate opener, not permission to fill or submit.
    # A clear vehicle inquiry label wins over incidental metadata such as
    # a provider's pricing, payment, consent or purchase widget identifiers.
    recognized = bool(CTA_VARIANT_RE.search(label) or CTA_RE.search(label))
    if recognized and not AMBIGUOUS_CTA_RE.fullmatch(words(text)):
        return True
    # Unclear labels still need independent purpose evidence.
    if CTA_BAD_RE.search(meta) or transaction_flow(href, label + ' ' + meta):
        return False
    explicit = bool(CTA_TARGET_RE.search(route + ' ' + meta))
    if AMBIGUOUS_CTA_RE.fullmatch(words(text)):
        return explicit or bool(CTA_VARIANT_RE.search(words(aria)))
    return explicit or bool(re.search(
        r'\b(?:contact|inquiry|availability|quote|e price|request info)\b', route
    ))


@dataclass
class LeadField:
    marker: str
    kind: str
    attrs: dict


@dataclass
class LeadTarget:
    page: Page
    frame: Frame
    marker: str
    native: bool
    fields: list[LeadField]
    text: str
    score: int
    source: str
    discovery_key: str = ""
    owner_marker: str = ""
    owner_safe: bool = False
    signature: tuple = ()
    selected_vdp: str = ''
    selected_ids: tuple = ()
    filled: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    form_purpose: str = ""
    form_action: str = ""

    @property
    def scope(self):
        return self.frame.locator(f'[{SCOPE}="{self.marker}"]')

    def locator(self, f):
        return self.frame.locator(f'[{MARK}="{f.marker}"]')


# Compatibility for callers that still use fill_fields() then submit_inquiry().
_TARGETS = WeakKeyDictionary()


def selected_target(page):
    return _TARGETS.get(page)


# Start at actual interactive fields (including Playwright's open-shadow-root traversal),
# then infer native form ownership or the smallest coherent custom container.
SCAN_JS = with_dom(r'''(els, prefix) => {
 const vis=diLayoutVisible;
 const up=diUp;
 const exposedChoice=e=>['checkbox','radio'].includes(e.type)&&!diClosest(e,'[inert]')&&[...(e.labels||[])].some(vis);
 const path=e=>{let a=[];for(let p=e;p;p=up(p))a.push(p);return a};
 for(const e of diAll(document,'[data-di-lead-scope]'))e.removeAttribute('data-di-lead-scope');
 const records=[];let i=0;
 for(const e of els){
  const tag=e.tagName.toLowerCase(),type=(e.type||e.getAttribute('type')||'').toLowerCase();
  if(['hidden','submit','button','reset','image','file'].includes(type)||(!vis(e)&&!exposedChoice(e))||e.disabled||diClosest(e,'[inert]'))continue;
  const root=e.getRootNode(),ids=(e.getAttribute('aria-labelledby')||'').split(/\s+/).filter(Boolean);
  const labels=[...(e.labels||[])].map(l=>l.innerText||l.textContent||'');
  if(!labels.length&&e.closest('label'))labels.push(e.closest('label').innerText||'');
  for(const id of ids){let label=root.getElementById?.(id)||document.getElementById(id);if(label)labels.push(label.innerText||label.textContent||'')}
  let prev=e.previousElementSibling; if(!labels.length&&prev&&/^(LABEL|SPAN|P|DIV)$/.test(prev.tagName)){
   let t=(prev.innerText||prev.textContent||'').trim();if(t.length<80&&!diOne(prev,'input,textarea,select,button'))labels.push(t);}
  // A custom field may put its label in a sibling wrapper or a parent with one input.
  if(!labels.some(x=>x.trim())){
   for(const p of path(e).slice(1,4)){
    if(p.matches('form,fieldset,body,main,section,[role=dialog]')||diAll(p,'input:not([type=hidden]),textarea,select').length!==1)break;
    const label=[...diAll(p,'label,legend,[data-label]')].filter(l=>!l.htmlFor||l.htmlFor===e.id);
    const t=label.length?label.map(l=>l.innerText||l.textContent||'').join(' '):(p.innerText||'').trim();
    if(t&&t.length<=80){labels.push(t);break;}
   }
  }
  const a={marker:diDocumentId+'f'+diStableId(e),tag,type,autocomplete:e.getAttribute('autocomplete')||'',name:e.getAttribute('name')||'',id:e.id||'',label:labels.join(' '),placeholder:e.getAttribute('placeholder')||'',aria:e.getAttribute('aria-label')||'',required:!!e.required||e.getAttribute('aria-required')==='true'||/\brequired\b|\*/i.test(labels.join(' ')),readonly:!!e.readOnly,visibleChoice:exposedChoice(e),value:e.value||'',tabindex:e.getAttribute('tabindex')||'',options:tag==='select'?[...e.options].map(o=>({text:o.textContent||'',value:o.value,disabled:o.disabled})):[]};
  e.setAttribute('data-di-lead-field',a.marker);records.push({e,a,anc:path(e),owner:e.form||diClosest(e,'form')});
 }
 const signature=r=>[r.a.type,r.a.autocomplete,r.a.name,r.a.id,r.a.label,r.a.placeholder,r.a.aria].join(' ');
 const contact=r=>/email|e-mail|phone|mobile|telephone|\btel\b/i.test(signature(r));
 const name=r=>/\bname\b|first.?name|last.?name|fname|lname|given|family|surname|full.?name|customer.?name/i.test(signature(r));
 const candidate=new Set();
 const controls='button,input[type=button],input[type=submit],input[type=image],[role=button],a[role=button]';
 // Consider the native owner AND the smallest local contact region, even
 // inside a page-wide HTML form. Do not combine independent native owners.
 for(const r of records){
  if(r.owner)candidate.add(r.owner);
  if(!contact(r))continue;
  let weak=null;
  for(const p of r.anc.slice(1,15)){
   if(['BODY','HTML','MAIN'].includes(p.tagName))break;
   const group=records.filter(q=>q.anc.includes(p)&&q.owner===r.owner);
   if(group.length>24)break;
   if(!group.some(name)||group.length<2)continue;
   if(!weak)weak=p;
   // Group the actual contact fields even when the terminal button has an unfamiliar label.
   const action=diAll(p,controls).some(b=>vis(b)&&!b.disabled&&b.getAttribute('aria-disabled')!=='true'&& !/^(?:close|cancel|back|reset|dismiss|subscribe|sign up)(?:[.!])?$/i.test([b.innerText||b.value||b.getAttribute('aria-label')||''].join(' ').trim()));
   if(action||p.matches('[role=dialog],dialog,[aria-modal=true]')||p===r.owner){candidate.add(p);break;}
   if(p===r.owner)break;
  }
  if(weak)candidate.add(weak);
 }
 let j=0,out=[];
 for(const p of candidate){
  const native=p.tagName==='FORM';
  const group=records.filter(q=>native?q.owner===p:q.anc.includes(p));
  if(!group.length)continue;
  const owners=[...new Set(group.map(q=>q.owner))];
  if(owners.length!==1)continue;
  const owner=owners[0];
  // A nested visual scope may use a broader native owner. Its complete
  // owner field schema is evaluated separately before native-owned clicks.
  const ownerFields=owner?records.filter(q=>q.owner===owner).map(q=>q.a):[];
  const marker=diDocumentId+'s'+diStableId(p);p.setAttribute('data-di-lead-scope',marker);
  if(owner)owner.setAttribute('data-di-native-owner',diDocumentId+'o'+diStableId(owner));
  const text=diText(p).slice(0,2500);
  const region=diClosest(p,'section,article,[role=region],dialog,[role=dialog]');
  const heading=(diAll(p,'h1,h2,h3,h4,legend,[role=heading]').find(vis)?.innerText||'');
  let localHeading='';
  for(let q=p,n=0;q&&n<3&&!localHeading;q=up(q),n++){
   if(q.matches('body,html,main,header,nav,footer'))break;
   const h=q.previousElementSibling;
   if(h&&h.matches('h1,h2,h3,h4,legend,[role=heading]')&&vis(h))localHeading=diLabel(h);
   if(!localHeading&&q!==p){
    const direct=[...q.children].find(h=>h.matches('h1,h2,h3,h4,legend,[role=heading]')&&vis(h));
    if(direct)localHeading=diLabel(direct);
   }
  }
  if(!localHeading&&region&&region!==p)localHeading=diAll(region,'h1,h2,h3,h4,legend,[role=heading]').find(vis)?.innerText||'';
  const outer=diClosest(p,'header,nav,footer,[role=navigation]');
  const dialog=diClosest(p,'dialog,[role=dialog],[aria-modal=true]');
  const dialogText=dialog?diText(dialog).slice(0,4000):'';
  const actionLabels=diAll(p,controls).filter(vis).map(b=>[b.innerText,b.value,b.getAttribute('aria-label')].filter(Boolean).join(' ').trim()).filter(Boolean);
  const key=JSON.stringify([diDocumentId,diStableId(p),dialog?diStableId(dialog):0,group.map(q=>[q.a.type,q.a.name,q.a.id,q.a.label]),heading]);
  out.push({marker,native,ownerMarker:owner?.getAttribute('data-di-native-owner')||'',ownerFields,scopeKey:key,fields:group.map(q=>q.a),text,heading,localHeading,dialogText,actionLabels,outer:!!outer,action:(owner||p).getAttribute('action')||''});
 }
 return out;
}''')


def unavailable_inquiry(text):
    # Scoped to the form/dialog, not footer disclaimers or related vehicles.
    return bool(
        re.search(
            r"\b(?:this|selected|the requested) vehicle (?:may (?:already )?be sold|(?:has (?:already )?been|is (?:already )?) sold|is no longer available)\b",
            words(text),
        )
    )


# Distinguish stable vehicle identity from arbitrary numeric query parameters.
VIN_TOKEN = re.compile(
    r'(?<![A-Za-z0-9])(?=[A-HJ-NPR-Z0-9]{0,16}\d)(?=[A-HJ-NPR-Z0-9]{0,16}[A-HJ-NPR-Z])[A-HJ-NPR-Z0-9]{17}(?![A-Za-z0-9])',
    re.I,
)
ID_TOKEN = re.compile(r'(?<![A-Za-z0-9])[a-f0-9]{32}(?![A-Za-z0-9])', re.I)
STOCK_LABEL = re.compile(
    r'\b(?:stock(?:\s*(?:number|no\.?|#))|stock(?=\s*:))\s*[:#]?\s*([A-Z0-9][A-Z0-9-]{3,24})\b',
    re.I,
)


def vehicle_identifiers(url, text=''):
    p = urlsplit(url)
    path = unquote(p.path)
    values = {
        m.group(0).upper() for m in VIN_TOKEN.finditer(path + '?' + unquote(p.query))
    }
    values.update(m.group(0).upper() for m in ID_TOKEN.finditer(path))
    for k, vs in parse_qs(p.query).items():
        if words(k).replace(' ', '') in (
            'vin',
            'stock',
            'stocknumber',
            'stockno',
            'vehicleid',
            'inventoryid',
            'vehicleidentificationnumber',
        ):
            values.update(
                v.upper() for v in vs if re.fullmatch(r'[A-Za-z0-9-]{4,40}', v)
            )
    # A distinct stock-shaped route segment, not the model/year or store code.
    values.update(
        v.upper()
        for v in path.split('/')
        if re.fullmatch(r'[A-Za-z]{1,5}\d{4,12}[A-Za-z]?', v)
    )
    # Only use a unique labelled VIN or stock in visible page text. Related cards
    # may have multiple IDs; ambiguity must not become identity evidence.
    labelled_vins = {
        m.upper()
        for m in re.findall(r'\bVIN\s*[:#]?\s*([A-HJ-NPR-Z0-9]{17})\b', text, re.I)
        if VIN_TOKEN.fullmatch(m)
    }
    stocks = {
        m.group(1).upper()
        for m in STOCK_LABEL.finditer(text)
        if any(c.isdigit() for c in m.group(1))
    }
    if len(labelled_vins) == 1:
        values.update(labelled_vins)
    if len(stocks) == 1:
        values.update(stocks)
    for m in re.finditer(
        r'\b(?:vehicle[ _-]?id|inventory[ _-]?id|stock[ _-]?(?:number|no))\s*:\s*([A-Z0-9-]{4,40})\b',
        text,
        re.I,
    ):
        if any(c.isdigit() for c in m.group(1)):
            values.add(m.group(1).upper())
    return values


def vehicle_specific_destination(vdp, current, text='', identifiers=()):
    first = urlsplit(vdp)
    second = urlsplit(current)
    from .inventory import url_key

    a, b = urlsplit(url_key(vdp)), urlsplit(url_key(current))
    same = (
        a.hostname,
        a.path.rstrip('/'),
        sorted(parse_qs(a.query).items()),
        a.fragment,
    ) == (b.hostname, b.path.rstrip('/'), sorted(parse_qs(b.query).items()), b.fragment)
    known = vehicle_identifiers(vdp) | set(identifiers)
    dest = vehicle_identifiers(current, text)
    known_vins = {v for v in known if VIN_TOKEN.fullmatch(v)}
    url_vins = {v for v in vehicle_identifiers(current) if VIN_TOKEN.fullmatch(v)}
    scoped_vins = {v for v in vehicle_identifiers('', text) if VIN_TOKEN.fullmatch(v)}
    if known_vins and any(vs and not known_vins & vs for vs in (url_vins, scoped_vins)):
        return False
    return same or bool(known & dest)


async def selected_vehicle_ids(page):
    from .inventory import snapshots, structured_nodes, vehicle_record, web_url, url_key

    ids = vehicle_identifiers(page.url)
    try:
        ss = await snapshots(page)
        for snap in ss:
            if url_key(snap.get('base') or page.url) != url_key(page.url):
                continue
            ids.update(vehicle_identifiers(page.url, snap.get('text', '')))
            for node in structured_nodes(snap):
                if not vehicle_record(node):
                    continue
                d = {str(k).lower(): v for k, v in node.items()}
                link = next(
                    (
                        d[k]
                        for k in ('vdpurl', 'detailurl', 'vehicleurl', 'url')
                        if isinstance(d.get(k), str)
                    ),
                    None,
                )
                resolved = web_url(page.url, link)
                vin = str(
                    d.get('vin') or d.get('vehicleidentificationnumber') or ''
                ).upper()
                if not (
                    (resolved and url_key(resolved) == url_key(page.url)) or vin in ids
                ):
                    continue
                if VIN_TOKEN.fullmatch(vin):
                    ids.add(vin)
                for k in (
                    'stock',
                    'stocknumber',
                    'stockno',
                    'vehicleid',
                    'inventoryid',
                ):
                    v = str(d.get(k) or '').upper()
                    if re.fullmatch(r'[A-Z0-9-]{4,40}', v):
                        ids.add(v)
    except Exception as exc:
        LOG.info('vehicle identity capture incomplete: %s', type(exc).__name__)
    return ids


async def target_vehicle_text(target):
    try:
        data = await target.scope.evaluate(
            with_dom(
                """e=>diAll(e,'input[type=hidden]').filter(x=>/vin|stock|vehicle.?id|inventory.?id/i.test(x.name+' '+x.id)).map(x=>(x.name||x.id).replace(/([a-z])([A-Z])/g,'$1 $2')+': '+x.value).join(' ')"""
            )
        )
        # Expose only vehicle identifier controls to the matcher, not contact data.
        return target.text + ' ' + data
    except Exception:
        return target.text


async def target_matches_vehicle(target, vdp, identifiers):
    if transaction_flow(target.page.url) or transaction_flow(target.frame.url):
        return False
    text = await target_vehicle_text(target)
    known = vehicle_identifiers(vdp) | set(identifiers)
    known_vins = {v for v in known if VIN_TOKEN.fullmatch(v)}
    observed = vehicle_identifiers(target.frame.url, text) | vehicle_identifiers(
        target.page.url
    )
    observed_vins = {v for v in observed if VIN_TOKEN.fullmatch(v)}
    if known_vins and observed_vins and not known_vins & observed_vins:
        return False
    # A conflicting VIN embedded in the selected iframe/form must not be
    # masked by the parent VDP URL, which necessarily contains the old VIN.
    scoped_vins = {v for v in vehicle_identifiers('', text) if VIN_TOKEN.fullmatch(v)}
    frame_vins = {
        v for v in vehicle_identifiers(target.frame.url) if VIN_TOKEN.fullmatch(v)
    }
    if known_vins and any(
        vs and not known_vins & vs for vs in (scoped_vins, frame_vins)
    ):
        return False
    associated = vehicle_specific_destination(
        vdp, target.page.url, text, identifiers
    ) or vehicle_specific_destination(vdp, target.frame.url, text, identifiers)
    if not associated:
        return False

    # A generic Contact Us form can appear without changing the parent VDP URL.
    # The parent URL alone is NOT vehicle evidence for these forms.
    purpose = getattr(target, 'form_purpose', '')
    action = urljoin(target.frame.url, getattr(target, 'form_action', ''))
    generic = bool(
        GENERIC_CONTACT_RE.search(words(target.source))
        or GENERIC_CONTACT_RE.search(purpose + " " + words(target.text))
        or GENERIC_CONTACT_ROUTE_RE.search(urlsplit(action).path)
        or GENERIC_CONTACT_ROUTE_RE.search(urlsplit(target.frame.url).path)
        or GENERIC_CONTACT_ROUTE_RE.search(urlsplit(target.page.url).path)
    )
    if not generic:
        return True

    # Use form-local VIN/stock/vehicle ID evidence, not the parent VDP URL.
    scoped_ids = vehicle_identifiers('', text)
    if getattr(target, 'form_action', ''):
        # Do not let relative/self-posting forms inherit a VIN from the page URL.
        from .inventory import url_key
        if url_key(action) not in (url_key(vdp), url_key(target.page.url)):
            scoped_ids |= vehicle_identifiers(target.form_action)
    if target.frame.url not in (target.page.url, vdp):
        scoped_ids |= vehicle_identifiers(target.frame.url)
    scoped_vins = {v for v in scoped_ids if VIN_TOKEN.fullmatch(v)}
    if known_vins and scoped_vins and not (known_vins & scoped_vins):
        return False
    if known & scoped_ids:
        return True

    # A vehicle-specific availability/price inquiry can legitimately omit its VIN.
    # The opened form itself must state that purpose; the clicked label cannot.
    if VEHICLE_FORM_PURPOSE_RE.search(words(purpose + ' ' + text)):
        return True
    LOG.info('lead candidate rejected: generic contact form has no vehicle-specific evidence')
    return False


def promotional_form(raw, frame_url=''):
    # A CTA must not lend its inquiry context to an unrelated coupon/voucher.
    route = words(urlsplit(frame_url).path + ' ' + raw.get('action', ''))
    heading = words(raw.get('heading', ''))
    dialog = words(raw.get('dialogText', ''))
    return bool(
        re.search(r'\b(?:voucher|redemption|coupon|sweepstakes)\b', route)
        or re.search(
            r'\b(?:voucher|coupon|sweepstakes|claim (?:your|a) (?:reward|offer)|redeem (?:your|a) (?:reward|offer))\b',
            heading + ' ' + dialog,
        )
    )


FIELD_HARD_BLOCK = re.compile(
    r'\b(?:password|ssn|social security|date of birth|dob|birth ?date|annual income|credit score|employer|employment|driver.?s? licen[cs]e|license number|down payment|trade in mileage)\b',
    re.I,
)
FIELD_NOISE = re.compile(r'\b(?:search|keyword|log ?in|sign in)\b', re.I)


def field_description(a):
    return words(
        ' '.join(
            str(a.get(k, ''))
            for k in (
                'name',
                'id',
                'label',
                'aria',
                'placeholder',
                'autocomplete',
                'type',
            )
        )
    )


def unsafe_field(a):
    return a.get('type') == 'password' or bool(
        FIELD_HARD_BLOCK.search(field_description(a))
    )


def evaluate_group(raw, page, frame, source):
    if transaction_flow(
        getattr(frame, 'url', ''),
        raw.get('heading', '') + ' ' + ' '.join(raw.get('actionLabels', [])),
    ):
        return None, 'transaction workflow, not an inquiry'
    if promotional_form(raw, getattr(frame, 'url', '')):
        return None, 'unrelated promotional form'
    fields = []
    for a in raw['fields']:
        label = ' '.join(
            str(a.get(k, ''))
            for k in (
                'name',
                'id',
                'label',
                'aria',
                'placeholder',
                'autocomplete',
                'type',
            )
        )
        if re.search(
            r'\b(?:friend.?s? (?:name|email)|recipient (?:name|email))\b', words(label)
        ):
            return None, 'unrelated customer field'
        if unsafe_field(a):
            return None, 'prohibited field'
        if a.get('type') == 'search' or FIELD_NOISE.search(words(label)):
            continue
        if a.get('tabindex') == '-1' and re.search(
            r'\b(?:website|fax|honeypot|honey|hp)\b', words(label)
        ):
            continue
        kind = classify_field(
            a.get('autocomplete', ''),
            a.get('type', ''),
            a.get('name', ''),
            a.get('id', ''),
            a.get('label', ''),
            a.get('placeholder', ''),
            a.get('aria', ''),
        )
        if (
            a.get('tag') == 'textarea'
            and kind == 'unknown'
            and re.search(r'\bhow can we help\b', words(label))
        ):
            kind = 'message'
        if a.get('type') in ('checkbox', 'radio') or a.get('tag') == 'select':
            kind = 'choice'
        fields.append(LeadField(a['marker'], kind, a))
    kinds = {f.kind for f in fields}
    text = raw.get('text', '')
    heading = raw.get('heading', '')
    purpose = words(heading + ' ' + ' '.join(raw.get('actionLabels', [])))
    if re.search(
        r'\b(?:coverage quote|warranty quote|protection package|send to friend|share vehicle|window sticker|schedule service|parts request)\b',
        purpose,
    ):
        return None, 'non-vehicle-sales inquiry purpose'
    if unavailable_inquiry(heading + ' ' + text + ' ' + raw.get('dialogText', '')):
        return (
            None,
            'selected vehicle unavailable; similar-vehicle inquiry is not equivalent',
        )
    if PROHIBITED_RE.search(words(heading + ' ' + raw.get('action', ''))) or re.search(
        r'\b(?:newsletter|subscribe|test drive|schedule appointment|reserve vehicle|place order|checkout|complete purchase|buy now|pay deposit|credit|finance application|trade in appraisal|send to friend|share vehicle|coverage quote|extended warranty|service quote)\b',
        words(heading),
    ):
        return None, 'prohibited form purpose'
    if not ('name' in kinds or {'first_name', 'last_name'} <= kinds):
        return None, 'no full customer name mapping'
    if not ({'email', 'phone'} & kinds):
        return None, 'no contact field'
    if (
        raw.get('outer')
        and source == 'inline'
        and not (CTA_VARIANT_RE.search(purpose) or CTA_RE.search(purpose))
    ):
        return None, 'unrelated header/footer widget'
    # Text is a positive contextual signal; the actual field schema is stronger.
    context = words(
        heading
        + ' '
        + raw.get('localHeading', '')
        + ' '
        + raw.get('dialogText', '')
        + ' '
        + ' '.join(raw.get('actionLabels', []))
        + ' '
        + text
    )
    relevant = bool(
        CTA_VARIANT_RE.search(context)
        or CTA_RE.search(context)
        or re.search(
            r'\b(?:vehicle|vin|availability|contact|inquiry|quote|interested)\b',
            context,
        )
    )
    complete_contact = {'email', 'phone'} <= kinds and bool(raw.get('actionLabels'))
    if (
        not relevant
        and source == 'inline'
        and 'message' not in kinds
        and not complete_contact
    ):
        return None, 'no inquiry context'
    if re.search(
        r'\b(?:newsletter|subscription|subscribe|create account|sign up for (?:offers|updates)|sign in)\b',
        words(
            heading
            + ' '
            + raw.get('localHeading', '')
            + ' '
            + raw.get('dialogText', '')
            + ' '
            + ' '.join(raw.get('actionLabels', []))
        ),
    ):
        return None, 'unrelated signup purpose'
    # Reject sensitive controls in the true owner too, even if the visible
    # customer fields are in a smaller nested panel.
    if any(unsafe_field(a) for a in raw.get('ownerFields', [])):
        return None, 'prohibited field in native owner'
    # Prefer a complete native form or a coherent contact region with its
    # own terminal control. Absence of a terminal button is not form absence.
    terminal_hint = bool(
        re.search(
            r'\b(?:submit|send|request|availability|inquir|interested|quote)\w*\b',
            purpose,
        )
    )
    score = (
        10
        + 3 * raw['native']
        + 3 * relevant
        + 2 * ('message' in kinds)
        + 2 * ({'email', 'phone'} <= kinds)
        + 3 * terminal_hint
        - max(0, len(fields) - 10)
    )
    duplicates = sum(
        max(0, sum(f.kind == kind for f in fields) - 1)
        for kind in ('name', 'first_name', 'last_name', 'email', 'phone', 'message')
    )
    score -= 4 * duplicates
    if source != 'inline':
        score += 2
    target = LeadTarget(
        page, frame, raw['marker'], raw['native'], fields, text, score, source
    )
    target.form_purpose = words(
        heading + ' ' + raw.get('localHeading', '') + ' ' + raw.get('dialogText', '') + ' ' + ' '.join(raw.get('actionLabels', []))
    )
    target.form_action = raw.get('action', '')
    target.owner_marker = raw.get('ownerMarker', '')
    # Rebind only the identical field schema and purpose after a framework
    # replaces the form element. Do not attach to a different form just
    # because it also contains an email box.
    target.signature = (
        bool(raw['native']),
        words(heading),
        tuple(
            sorted(
                (
                    f.kind,
                    f.attrs.get('tag', ''),
                    f.attrs.get('type', ''),
                    words(f.attrs.get('name', '')),
                    words(
                        f.attrs.get('label', '')
                        or f.attrs.get('aria', '')
                        or f.attrs.get('placeholder', '')
                    ),
                )
                for f in fields
            )
        ),
    )
    # Allow native-owned scoped clicks only when the rest of the form has
    # no other customer or unknown fields (e.g. a second lead form).
    scoped = {a['marker'] for a in raw['fields']}
    target.owner_safe = all(
        a['marker'] in scoped
        or a.get('type') == 'search'
        or FIELD_NOISE.search(field_description(a))
        for a in raw.get('ownerFields', [])
    )
    return target, ''


async def scan_visible_forms(
    page, source='inline', *, baseline=None, discovery_key='', fingerprints=None
):
    """Read every visible contact region; CTA context applies only to changed regions."""
    from .browser import frame_visible

    found = []
    for frame in list(page.frames):
        try:
            if not await frame_visible(frame):
                continue
            raw_groups = await frame.locator('input,textarea,select').evaluate_all(
                SCAN_JS, uuid.uuid4().hex
            )
            for raw in raw_groups:
                from .inventory import url_key

                fp = (id(frame), url_key(frame.url), raw.get('scopeKey', raw['marker']))
                if fingerprints is not None:
                    fingerprints.add(fp)
                origin = source if baseline is None or fp not in baseline else 'inline'
                target, reason = evaluate_group(raw, page, frame, origin)
                if target:
                    target.discovery_key = (
                        discovery_key if origin != 'inline' else 'inline'
                    )
                    found.append(target)
                    LOG.info(
                        'lead candidate accepted frame=%s score=%s fields=%s source=%s',
                        frame.url,
                        target.score,
                        [f.kind for f in target.fields],
                        origin,
                    )
                else:
                    LOG.info(
                        'lead candidate rejected frame=%s reason=%s fields=%s',
                        frame.url,
                        reason,
                        [
                            {
                                k: a.get(k, '')
                                for k in (
                                    'tag',
                                    'type',
                                    'autocomplete',
                                    'name',
                                    'id',
                                    'label',
                                    'placeholder',
                                    'aria',
                                    'required',
                                )
                            }
                            for a in raw['fields']
                        ],
                    )
                    await frame.locator(f'[{SCOPE}="{raw["marker"]}"]').evaluate_all(
                        '(els)=>els.forEach(e=>e.removeAttribute("data-di-lead-scope"))'
                    )
        except Exception as exc:
            LOG.info(
                'lead scan unavailable frame=%s reason=%s', frame.url, str(exc)[:300]
            )
    return sorted(found, key=lambda t: -t.score)


CTA_JS = with_dom(r'''(els,prefix)=>els.flatMap((e,i)=>{
 const explicit=e.matches('a,button,input[type=button],summary,[role=button],[role=link],[aria-controls],[aria-haspopup],[data-action],[data-cta],[data-target],[data-bs-target],[onclick],[tabindex]');
 if(!explicit&&(!e.matches('div,span,label,[class*=button i],[class*=cta i]')||e.children.length>3||((e.innerText||'').trim().length>100)))return [];
 const r=e.getBoundingClientRect(),s=getComputedStyle(e);if(!diLayoutVisible(e)||e.disabled||diClosest(e,'[inert]')||e.getAttribute('aria-disabled')==='true')return [];
 const owner=e.form||diClosest(e,'form');
 if(['submit','reset','image'].includes(e.getAttribute('type'))||(owner&&['BUTTON','INPUT'].includes(e.tagName)&&e.type==='submit'))return [];
 const lead=diClosest(e,'[data-di-lead-scope]');
 if(lead&&diAll(lead,'input[type=email],input[type=tel],textarea').some(diLayoutVisible)&&!e.matches('[aria-controls],[data-target],[data-bs-target],a[href^="#"]:not([href="#"])'))return [];
 if(!explicit){
   if((s.cursor!=='pointer'&&!e.matches('[class*=button i],[class*=cta i]'))||!e.matches('div,span,label,[class*=button i],[class*=cta i]')||e.children.length>3||((e.innerText||'').trim().length>100))return [];
   if(diClosest(diUp(e),'a,button,[role=button],[role=link],[onclick],[tabindex]')||diOne(e,'a,button,input,[role=button],[role=link],[onclick]'))return [];
 }
 // Inspect metadata, not JavaScript execution. Read only attributes that describe purpose/target.
 if(e.tagName==='A'&&!e.hasAttribute('href')&&!e.hasAttribute('tabindex')&&!e.hasAttribute('onclick')&&!e.hasAttribute('role')&&s.cursor!=='pointer'&&!e.classList.contains('cursor-pointer')&&!e.matches('[data-action],[data-cta],[data-target],[data-bs-target]'))return [];
 const root=e.getRootNode();
 const ids=(e.getAttribute('aria-labelledby')||'').split(/\s+/).filter(Boolean);
 const described=ids.map(id=>(root.getElementById?.(id)||document.getElementById(id))?.textContent||'');
 const metadata=[e.id,...Array.from(e.attributes).filter(a=>a.name==='aria-controls'||/^data-.*(?:action|cta|target|modal|dialog|form|purpose|label|toggle|testid)/i.test(a.name)).map(a=>a.value)];
 const targets=['aria-controls','data-target','data-bs-target'].map(name=>e.getAttribute(name)||'');
 const href=e.getAttribute('href')||'';
 // Only local fragment references; no hidden endpoint calls or JS execution.
 if(href.startsWith('#'))targets.push(href);
 for(const ref of targets){
   const id=ref.replace(/^#/,'');
   if(!id||!/^[-\w:.]+$/.test(id))continue;
   const target=root.getElementById?.(id)||document.getElementById(id);
   if(target){
     metadata.push(target.id,target.getAttribute('aria-label')||'',diOne(target,'h1,h2,h3,legend,[role=heading]')?.textContent||'');
     const fields=diAll(target,'input,textarea,select').map(x=>[x.type,x.name,x.id,x.getAttribute('autocomplete'),x.getAttribute('placeholder')].join(' '));
     if(fields.some(v=>/email|phone|telephone|\btel\b/i.test(v))&&fields.some(v=>/name|given|family|surname/i.test(v))&&fields.some(v=>/message|comment|inquiry/i.test(v)))metadata.push('contact form');
     for(const f of [...diAll(target,'form')].slice(0,4))metadata.push(f.getAttribute('aria-label')||'',f.getAttribute('data-gf_title')||'',f.getAttribute('action')?.split('?')[0]||'');
   }
 }
 const parts=[];for(let p=e,n=0;p&&n<12;p=diUp(p),n++){if(p.id){parts.push('#'+p.id);break;}parts.push(p.tagName+':'+(p.parentElement?[...p.parentElement.children].indexOf(p):0));}
 const marker=diDocumentId+'a'+diStableId(e);e.setAttribute('data-di-lead-action',marker);
 const x=r.x+r.width/2,y=r.y+r.height/2;const point=x>=0&&y>=0&&x<innerWidth&&y<innerHeight;const hit=point?(root.elementFromPoint?.(x,y)||document.elementFromPoint(x,y)):null;
 const reachable=!!hit&&(hit===e||e.contains(hit));
 return [{marker,text:(e.innerText||e.value||'').trim(),aria:[e.getAttribute('aria-label'),e.getAttribute('title'),...described].filter(Boolean).join(' '),href:e.getAttribute('href')||'',metadata:metadata.filter(Boolean).join(' ').slice(0,1000),ordinal:i,stable:parts.reverse().join('/'),id:e.id||'',reachable,context:(e.closest('article,main,section,[role=dialog]')?.innerText||'').slice(0,450),outer:!!diClosest(e,'header,nav,footer,[role=navigation]'),nav:!!diClosest(e,'nav,[role=navigation]')}];
})''')


async def inquiry_actions(page):
    from .browser import frame_visible

    actions = []
    for frame in list(page.frames):
        try:
            if not await frame_visible(frame):
                continue
            rows = await frame.locator(
                'a,button,input[type=button],summary,[role=button],[role=link],[aria-controls],[aria-haspopup],[data-action],[data-cta],[data-target],[data-bs-target],[onclick],[tabindex],div,span,label,[class*=button i],[class*=cta i]'
            ).evaluate_all(CTA_JS, uuid.uuid4().hex)
            for a in rows:
                label = words(a['text'] + ' ' + a['aria'])
                href = a['href']
                meta = a.get('metadata', '')
                # Generic navigation destinations are not vehicle inquiries.
                # Skip them even when the site uses divs instead of footer/nav tags.
                if GENERIC_CONTACT_ROUTE_RE.search(urlsplit(href).path) and not vehicle_identifiers(href):
                    continue
                if a.get('outer') and GENERIC_CONTACT_RE.search(label):
                    continue
                if not cta_signal_allowed(a['text'], href, a['aria'], meta):
                    if (
                        CTA_VARIANT_RE.search(label)
                        or CTA_RE.search(label)
                        or CTA_TARGET_RE.search(words(meta))
                    ):
                        LOG.info('inquiry CTA rejected by purpose filter label=%s href=%s metadata=%s', label, href[:250], words(meta)[:300])
                    continue
                score = (
                    5
                    + 5 * bool(CTA_VARIANT_RE.search(label) or CTA_RE.search(label))
                    + 3
                    * bool(
                        re.search(
                            r'\b(?:availability|inquir\w*|quote|more info|interested|vehicle interest)\b',
                            label + ' ' + words(meta),
                        )
                    )
                    + 2
                    * bool(re.search(r'\b(?:vehicle|vin|msrp)\b', a['context'], re.I))
                )
                if re.search(
                    r'\b(?:request|unlock|get)\b.*\b(?:price|pricing|info|quote)\b',
                    label,
                ):
                    score += 3
                if CTA_TARGET_RE.search(words(meta)):
                    score += 3
                if GENERIC_CONTACT_RE.search(label):
                    score -= 8
                if re.search(r'\b(?:check|confirm|verify) (?:vehicle )?availability\b', label):
                    score += 12
                if a.get('reachable'):
                    score += 2
                if a.get('nav'):
                    score -= 3
                if re.search(
                    r'/express(?:/|$)|\b(?:checkout|digital retail|buy online)\b',
                    href + ' ' + words(meta),
                    re.I,
                ):
                    score -= 8
                key = (
                    label,
                    href,
                    frame.url,
                    (
                        'same-target'
                        if href.startswith('#') and len(href) > 1
                        else a.get('id') or str(a.get('stable', a.get('ordinal', '')))
                    ),
                )
                actions.append(
                    (score, key, frame.locator(f'[{ACTION}="{a["marker"]}"]'))
                )
        except Exception as exc:
            LOG.info(
                'inquiry CTA scan failed frame=%s reason=%s',
                frame.url,
                type(exc).__name__,
            )
    return sorted(actions, key=lambda item: -item[0])


async def loading_visible(page):
    from .browser import frame_visible

    for frame in list(page.frames):
        try:
            if not await frame_visible(frame):
                continue
            if await frame.evaluate(
                with_dom(
                    "()=>document.readyState==='loading'||diAll(document,'[aria-busy=true],[role=progressbar],.loading-animation').some(diVisible)"
                )
            ):
                return True
        except Exception:
            continue
    return False


def action_source_key(key):
    # Keep different destinations distinct across VDP reloads.
    return 'cta:' + hashlib.sha256(repr(key).encode()).hexdigest()[:20]


async def discover_lead(page, budget_s=30, exclude_sources=()):
    """Observe actual form changes after a single ordinary click.

    A branch may reveal one further eligible action only after the first form
    observation window has elapsed. Never race a late-loading form against a
    newly visible generic button. No form values are entered during discovery.
    """
    from .browser import (
        dismiss_overlays,
        advance_lazy_content,
        ensure_document_access,
        AccessRestricted,
        trial_with_obstruction_recovery,
    )
    from .submit import captcha_visible, blocked_page

    deadline = time.monotonic() + budget_s
    original = page
    vdp = page.url
    identifiers = await selected_vehicle_ids(page)
    tried = set(exclude_sources)
    clicks = 0

    async def accessible(dest):
        if dest.is_closed():
            return False
        if await captcha_visible(dest):
            raise AccessRestricted('interactive challenge; stopped', 'blocked_captcha')
        if await blocked_page(dest):
            raise AccessRestricted('access restricted; stopped')
        return True

    async def forms(
        dest, baseline=None, label='inline', key='inline', fingerprints=None
    ):
        if not await accessible(dest) or transaction_flow(dest.url):
            return None
        for target in await scan_visible_forms(
            dest, label, baseline=baseline, discovery_key=key, fingerprints=fingerprints
        ):
            if target.source in tried or target.discovery_key in tried:
                continue
            if await target_matches_vehicle(target, vdp, identifiers):
                target.selected_vdp = vdp
                target.selected_ids = tuple(identifiers)
                return target
            LOG.info('lead candidate rejected: not associated with selected vehicle frame=%s', target.frame.url)
        return None

    async def restore():
        if not await accessible(original):
            return False
        for extra in list(original.context.pages):
            if extra is not original and not extra.is_closed():
                if await accessible(extra):
                    await extra.close()
        response = await original.goto(
            vdp,
            wait_until='domcontentloaded',
            timeout=max(100, min(7000, int((deadline - time.monotonic()) * 1000))),
        )
        await ensure_document_access(original, response)
        return vehicle_specific_destination(vdp, original.url, identifiers=identifiers)

    # An inline form can be below the fold or mounted by scrolling. Check it
    # before ranking buttons, even if a generic CTA is already present.
    scrolls = 0
    inline_until = min(deadline, time.monotonic() + 5)
    while time.monotonic() < inline_until:
        target = await forms(original)
        if target:
            return target
        if scrolls == 0:
            if await dismiss_overlays(original):
                target = await forms(original)
                if target:
                    return target
        if scrolls >= 4 or not await advance_lazy_content(original):
            break
        scrolls += 1
        await asyncio.sleep(0.35)
    target = await forms(original)
    if target:
        return target
    LOG.info('inline inquiry pass complete: no eligible form; checking inquiry CTAs')
    idle_since = time.monotonic()
    while time.monotonic() < deadline and clicks < 7:
        target = await forms(original)
        if target:
            return target
        if await dismiss_overlays(original):
            target = await forms(original)
            if target:
                return target
        actions = await inquiry_actions(original)
        candidate = next(
            (
                a
                for a in actions
                if action_source_key(a[1]) not in tried and a[1][0] not in tried
            ),
            None,
        )
        if candidate is None:
            LOG.info('inquiry CTA rescan eligible=%s scrolls=%s', len(actions), scrolls)
            if scrolls < 3:
                scrolls += 1
                await advance_lazy_content(original)
            elif time.monotonic() - idle_since > 12 and not await loading_visible(
                original
            ):
                break
            await asyncio.sleep(0.4)
            continue

        idle_since = time.monotonic()
        branch = action_source_key(candidate[1])
        current = original
        for depth in range(2):
            if time.monotonic() >= deadline or clicks >= 7:
                break
            score, key, loc = candidate
            baseline = set()
            # Record scope fingerprints without filling any field.
            await scan_visible_forms(current, fingerprints=baseline)
            previous = {a[1] for a in actions}
            before = set(current.context.pages)
            pre_url = current.url
            LOG.info(
                'inquiry CTA attempt depth=%s score=%s label=%s href=%s',
                depth,
                score,
                key[0],
                key[1],
            )
            clicks += 1
            # An inquiry opener may be covered by a separate popup. Prove
            # actionability and dismiss only the actual unrelated blocker
            # before dispatching this opener once. Never retry a real click.
            try:
                click_deadline = min(deadline, time.monotonic() + 14)
                try:
                    await trial_with_obstruction_recovery(
                        current, loc, deadline=click_deadline, trial_timeout_ms=8000
                    )
                except AccessRestricted:
                    raise
                except Exception:
                    # A dismissal may replace the opener's DOM node. Rebind
                    # only an unambiguous same-identity action, before any real
                    # CTA click has been dispatched.
                    if (
                        time.monotonic() >= click_deadline
                        or await loc.count() == 1
                        or current.url != pre_url
                    ):
                        raise
                    matches = [a for a in await inquiry_actions(current) if a[1] == key]
                    if len(matches) != 1:
                        raise
                    loc = matches[0][2]
                    await trial_with_obstruction_recovery(
                        current, loc, deadline=click_deadline, trial_timeout_ms=8000
                    )
                if not await accessible(current):
                    raise RuntimeError('inquiry page closed')
                await loc.click(
                    timeout=max(
                        100, min(8000, int((deadline - time.monotonic()) * 1000))
                    )
                )
            except AccessRestricted:
                raise
            except Exception as exc:
                LOG.info('inquiry CTA click: %s', str(exc)[:1600])
            until = min(deadline, time.monotonic() + 13.0)
            next_actions = []
            inspected_overlays = set()
            scrolled = set()
            while time.monotonic() < until:
                pages = [p for p in current.context.pages if p not in before] + [
                    current
                ]
                for dest in pages:
                    if not await accessible(dest) or transaction_flow(dest.url):
                        continue
                    # A generic destination with no selected vehicle identity is
                    # not a candidate. Stop this branch instead of rescanning it.
                    if GENERIC_CONTACT_ROUTE_RE.search(urlsplit(dest.url).path) and not vehicle_specific_destination(vdp, dest.url, identifiers=identifiers):
                        until = time.monotonic()
                        continue
                    # Scan first; generic dialog dismissal can close a real inquiry.
                    target = await forms(dest, baseline, key[0], branch)
                    if target:
                        return target
                    if dest not in inspected_overlays:
                        inspected_overlays.add(dest)
                        await dismiss_overlays(dest, limit=1, protect_inquiry=True)
                    if dest not in scrolled and time.monotonic() > until - 3:
                        scrolled.add(dest)
                        await advance_lazy_content(dest)
                await asyncio.sleep(0.35)
            # Enumerate further buttons only after the observation window.
            # Do not scan and rerank the whole page on every form poll.
            if depth == 0 and time.monotonic() < deadline:
                for dest in [p for p in current.context.pages if p not in before] + [
                    current
                ]:
                    if not await accessible(dest) or transaction_flow(dest.url):
                        continue
                    if GENERIC_CONTACT_ROUTE_RE.search(urlsplit(dest.url).path) and not vehicle_specific_destination(vdp, dest.url, identifiers=identifiers):
                        continue
                    target = await forms(dest, baseline, key[0], branch)
                    if target:
                        return target
                    for action in await inquiry_actions(dest):
                        if action_source_key(action[1]) in tried or action[1] == key:
                            continue
                        if (
                            dest is not current
                            or dest.url != pre_url
                            or action[1] not in previous
                        ):
                            next_actions.append((dest, action))
            if depth == 0 and next_actions:
                current, candidate = max(next_actions, key=lambda pair: pair[1][0])
                # Reacquire after the last scan; use the live candidate, not a
                # captured node from before the UI changed.
                actions = await inquiry_actions(current)
                candidate = next((a for a in actions if a[1] == candidate[1]), None)
                if candidate is not None:
                    continue
            break
        tried.add(branch)
        LOG.info('inquiry branch exhausted; no eligible form root=%s', branch)
        if time.monotonic() >= deadline:
            break
        try:
            if not await restore():
                break
        except AccessRestricted:
            raise
        except Exception as exc:
            LOG.info('inquiry branch restore failed: %s', str(exc)[:600])
            break
    return None


async def refresh_selected_scope(target):
    try:
        if await target.scope.count() == 1:
            return True
        if not target.signature or not target.selected_vdp:
            return False
        candidates = await scan_visible_forms(target.page, target.source)
        matches = [
            t
            for t in candidates
            if t.frame is target.frame and t.signature == target.signature
        ]
        if len(matches) != 1:
            return False
        fresh = matches[0]
        if not await target_matches_vehicle(
            fresh, target.selected_vdp, target.selected_ids
        ):
            return False
        target.marker = fresh.marker
        target.fields = fresh.fields
        target.owner_marker = fresh.owner_marker
        target.owner_safe = fresh.owner_safe
        target.form_purpose = fresh.form_purpose
        target.form_action = fresh.form_action
        LOG.info('rebound selected inquiry after DOM replacement')
        return True
    except Exception as exc:
        LOG.info('selected inquiry rebind failed: %s', str(exc)[:250])
        return False


def field_value(kind, identity):
    return {
        'first_name': identity.first_name,
        'last_name': identity.last_name,
        'name': identity.full_name,
        'email': identity.email,
        'phone': identity.phone,
        'zip': identity.zip,
        'message': TEST_MESSAGE,
    }.get(kind)


def matches_value(kind, actual, expected):
    if kind == 'phone':
        return re.sub(r'\D', '', actual) in (
            re.sub(r'\D', '', expected),
            '1' + re.sub(r'\D', '', expected),
        )
    return (
        normalized_text(actual) == normalized_text(expected)
        if kind == 'email'
        else actual.strip() == expected.strip()
    )


async def live_field(target, f):
    loc = target.locator(f)
    if await loc.count() == 1:
        return loc
    a = f.attrs
    if not a.get('id') and not a.get('name'):
        return loc
    try:
        if not await refresh_selected_scope(target):
            return loc
        matches = [
            q
            for q in target.fields
            if q.kind == f.kind
            and all(q.attrs.get(k) == a.get(k) for k in ('tag', 'type', 'name', 'id'))
        ]
        if len(matches) == 1 and await target.locator(matches[0]).count() == 1:
            return target.locator(matches[0])
        count = await target.scope.locator('input,textarea,select').evaluate_all(
            """(els,a)=>{let matches=els.filter(e=>e.tagName.toLowerCase()===a.tag&&(e.type||'')===a.type&&(!a.id||e.id===a.id)&&(!a.name||e.name===a.name));if(matches.length===1){matches[0].setAttribute('data-di-lead-field',a.marker);return 1}return 0}""",
            a,
        )
        if count:
            LOG.info('field re-bound after DOM replacement kind=%s', f.kind)
    except Exception as exc:
        LOG.info('field rebind kind=%s error=%s', f.kind, type(exc).__name__)
    return loc


async def choice_exposed(loc):
    if await loc.is_visible():
        return True
    try:
        return bool(
            await loc.evaluate(
                with_dom(
                    "e=>['checkbox','radio'].includes(e.type)&&!diClosest(e,'[inert]')&&[...(e.labels||[])].some(diLayoutVisible)"
                )
            )
        )
    except Exception:
        return False


async def set_choice(target, loc, checked=True):
    if await loc.is_checked() == checked:
        return
    # A visible native checkbox can still be covered by its own styled label.
    if await loc.is_visible():
        try:
            if checked:
                await loc.check(timeout=2000)
            else:
                await loc.uncheck(timeout=2000)
            return
        except Exception:
            if await loc.is_checked() == checked:
                return
    token = uuid.uuid4().hex
    found = await loc.evaluate(
        """(e,token)=>{let labels=[...(e.labels||[])].filter(l=>{let r=l.getBoundingClientRect(),s=getComputedStyle(l);return r.width>1&&r.height>1&&s.visibility!=='hidden'&&s.display!=='none'&&!l.closest('[hidden],[inert],[aria-hidden=true]')});if(labels.length!==1||e.disabled)return false;labels[0].setAttribute('data-di-choice-label',token);return true}""", token)
    if not found:
        raise RuntimeError('no uniquely associated visible choice label')
    label = target.frame.locator(f'[data-di-choice-label="{token}"]')
    try:
        if await loc.is_checked() != checked:
            await label.click(timeout=2500)
        if await loc.is_checked() != checked:
            raise RuntimeError('choice did not change')
    finally:
        await label.evaluate_all('(els)=>els.forEach(e=>e.removeAttribute("data-di-choice-label"))')


# Consent is an explicit inquiry choice, not an arbitrary required field.
# The test operator has authorized required consent on the selected inquiry.
# Optional marketing must remain declined, even if the site preselects it.
CONSENT_MARKETING = re.compile(
    r"\b(?:marketing|telemarketing|newsletters?|promotional|promotions?|advertising|offers|opt in|subscribe|(?:receive|get|send) (?:[a-z]+ ){0,3}updates|email updates|text updates|sms alerts|text alerts|sign me up|keep me (?:informed|updated)|news and updates)\b",
    re.I,
)
CONSENT_TERMS = re.compile(
    r"\b(?:consent|privacy|terms|agreement|agree|accept|acknowledg(?:e|ement)|permission|authorize|authorise|opt in|opt out|unsubscribe|storage and handling|data processing|(?:may|can) contact me|receive (?:sms|text messages)|send me (?:sms|text messages)|have read)\b",
    re.I,
)
CONSENT_DECLINE = re.compile(
    r"\b(?:do not (?:agree|accept|consent|contact|send|receive)|(?:decline|opt out of|unsubscribe from) (?:marketing|promotional|offers|telemarketing|newsletters|updates|communications)|no (?:marketing|promotional|offers|telemarketing|newsletters|updates))\b",
    re.I,
)
CONSENT_YES = re.compile(
    r"^(?:yes|i agree|agree|i accept|accept|i consent|consent|allow|i acknowledge|acknowledge|agreed|accepted|opt in)[.! ]*$",
    re.I,
)
CONSENT_NO = re.compile(
    r"^(?:no|no thanks|decline|do not consent|i do not consent|i do not agree|opt out|not now|disagree|i disagree)[.! ]*$",
    re.I,
)


def consent_details(a):
    label = words(' '.join(str(a.get(k, '')) for k in ('label', 'aria', 'name', 'id')))
    marketing = bool(CONSENT_MARKETING.search(label))
    consent = bool(CONSENT_TERMS.search(label))
    if not consent and re.search(
        r'\b(?:preferred contact|contact method|contact preference|department)\b', label
    ):
        return label, False, False
    return label, bool(marketing or consent), marketing


async def consent_required(loc, a):
    # Native/ARIA requirements take priority over a visual label; the scan
    # also captures explicit required markers used by custom checkbox widgets.
    live = await loc.evaluate(
        "e=>!!e.required||e.getAttribute('aria-required')==='true'"
    )
    label = words(a.get('label', '') + ' ' + a.get('aria', ''))
    return bool(live or (a.get('required') and not re.search(r'\boptional\b', label)))


def consent_option(text):
    label = words(text)
    if CONSENT_NO.fullmatch(label) or CONSENT_DECLINE.search(label):
        return 'no'
    if CONSENT_YES.fullmatch(label):
        return 'yes'
    # A descriptive affirmative option may include the policy itself.
    if re.match(
        r'^(?:yes[, ]+|i (?:agree|accept|consent|acknowledge|authorize|authorise)\b)',
        label,
    ):
        return 'yes'
    return ''


async def handle_consent_choice(target, f, loc):
    a = f.attrs
    label, consent, marketing = consent_details(a)
    if not consent:
        return False
    required = await consent_required(loc, a)
    if a['type'] == 'checkbox':
        negative = bool(CONSENT_DECLINE.search(label))
        # A negative checkbox is an optional opt-out, not affirmative consent.
        desired = negative or required
        if await loc.is_checked() != desired:
            await set_choice(target, loc, desired)
            LOG.info(
                'consent choice handled: %s name=%s',
                (
                    'declined'
                    if negative
                    else 'required accepted' if desired else 'optional unchecked'
                ),
                a.get('name', ''),
            )
        return True
    if a['tag'] == 'select':
        options = [o for o in a['options'] if not o['disabled'] and o.get('value')]
        no = next((o for o in options if consent_option(o['text']) == 'no'), None)
        yes = next((o for o in options if consent_option(o['text']) == 'yes'), None)
        # When marketing can be declined, do so, even on a mandatory
        # yes/no choice. Only accept affirmative consent when required.
        selected = (no or yes) if (required and marketing) else yes if required else no
        if selected:
            await loc.select_option(selected['value'], timeout=2000)
            LOG.info(
                'consent choice handled: %s name=%s',
                'declined' if selected is no else 'required accepted',
                a.get('name', ''),
            )
        return True
    if a['type'] == 'radio' and a.get('name'):
        group = [
            q
            for q in target.fields
            if q.attrs.get('type') == 'radio' and q.attrs.get('name') == a['name']
        ]
        # Radio requiredness is a group property; any member may declare it.
        choices = []
        for q in group:
            qloc = await live_field(target, q)
            if not await choice_exposed(qloc) or not await qloc.is_enabled():
                continue
            required = required or await consent_required(qloc, q.attrs)
            opt = consent_option(q.attrs.get('label', '') or q.attrs.get('aria', ''))
            if opt:
                choices.append((opt, q, qloc))
        no = next((c for c in choices if c[0] == 'no'), None)
        yes = next((c for c in choices if c[0] == 'yes'), None)
        selected = (no or yes) if (required and marketing) else yes if required else no
        if (
            selected
            and f.marker == selected[1].marker
            and not await selected[2].is_checked()
        ):
            await set_choice(target, selected[2], True)
            LOG.info(
                'consent choice handled: %s name=%s',
                'declined' if selected[0] == 'no' else 'required accepted',
                a.get('name', ''),
            )
        return True
    return True


# Recover an unmarked required consent only from actual, local validation feedback.
CONSENT_ERROR = re.compile(
    r"\b(?:required|mandatory|must|need to|have to|please (?:check|tick|accept|agree|consent|acknowledge|authorize|authorise|select|provide)|cannot proceed|before (?:you can )?(?:submit|continue))\b",
    re.I,
)
CONSENT_OPTIONAL = re.compile(
    r"\b(?:optional|not required|no consent required|not mandatory|not a condition of (?:purchase|sale))\b",
    re.I,
)
CONSENT_TOPICS = {
    'terms': re.compile(r'\b(?:terms|privacy|policy|agreement|conditions)\b', re.I),
    'text': re.compile(r'\b(?:sms|text(?: messages?)?)\b', re.I),
    'contact': re.compile(r'\b(?:contact|call|phone|telephone|email|communications)\b', re.I),
    'marketing': CONSENT_MARKETING,
}


def consent_error_message(message):
    return bool(
        CONSENT_ERROR.search(message) and not CONSENT_OPTIONAL.search(message)
    )


async def recover_required_consent(target):
    """Preflight only. Never dispatch a terminal submit to reveal an error."""
    if not await refresh_selected_scope(target):
        return
    if target.selected_vdp and not await target_matches_vehicle(
        target, target.selected_vdp, target.selected_ids
    ):
        return
    candidates = []
    for f in target.fields:
        a = f.attrs
        if f.kind != 'choice' or a.get('type') != 'checkbox':
            continue
        label, consent, marketing = consent_details(a)
        if not consent or CONSENT_DECLINE.search(label) or CONSENT_OPTIONAL.search(label):
            continue
        try:
            loc = await live_field(target, f)
            if not await choice_exposed(loc) or not await loc.is_enabled() or await loc.is_checked():
                continue
            state = await loc.evaluate(with_dom(r"""(e, marker)=>{
                const scope=diClosest(e,'[data-di-lead-scope="'+marker+'"]');
                const visibleText=n=>n&&diLayoutVisible(n)?(n.innerText||n.textContent||'').trim():'';
                const inside=n=>{for(let p=n;p;p=diUp(p))if(p===scope)return true;return false};
                const ids=(e.getAttribute('aria-errormessage')||'')+' '+(e.getAttribute('aria-describedby')||'');
                const feedback=ids.trim().split(/\s+/).filter(Boolean).map(id=>e.getRootNode().getElementById?.(id)||document.getElementById(id)).filter(inside).map(visibleText).filter(Boolean);
                return {native:!!(e.validity&&(e.validity.valueMissing||e.validity.customError)),invalid:e.getAttribute('aria-invalid')==='true',message:e.validationMessage||'',feedback};
            }"""), target.marker)
            linked = any(consent_error_message(words(msg)) for msg in state['feedback'])
            native = state['native'] and consent_error_message(words(state['message']))
            # Optional marketing is never inferred from a bare aria-invalid flag.
            explicit = linked or native or (state['invalid'] and not marketing)
            candidates.append((f, label, marketing, explicit))
        except Exception as exc:
            LOG.debug('consent feedback unavailable: %s', type(exc).__name__)
    if not candidates:
        return

    # Unlinked form-level errors are usable only when exactly one candidate
    # matches their stated purpose. A disabled button alone is NOT evidence.
    try:
        messages = await target.scope.evaluate(with_dom(r"""e=>diAll(e,'[role=alert],[aria-live],.error,.field-error,.validation-error,.invalid-feedback,.error-message,[data-error]').filter(diLayoutVisible).map(n=>(n.innerText||n.textContent||'').trim()).filter(Boolean).slice(0,30)"""))
    except Exception:
        messages = []
    proven = {f.marker for f, _, _, explicit in candidates if explicit}
    for message in messages:
        msg = words(message)
        if not consent_error_message(msg) or not (
            CONSENT_TERMS.search(msg) or re.search(r'\b(?:checkbox|sms|text messages?|contact permission)\b', msg)
        ):
            continue
        topics = {k for k, pattern in CONSENT_TOPICS.items() if pattern.search(msg)}
        matches = [
            (f, marketing)
            for f, label, marketing, _ in candidates
            if not topics or topics & {k for k, pattern in CONSENT_TOPICS.items() if pattern.search(label)}
        ]
        if len(matches) == 1 and not matches[0][1]:
            proven.add(matches[0][0].marker)

    for f, _, _, _ in candidates:
        if f.marker not in proven:
            continue
        try:
            # Revalidate the same scope and field before the ordinary UI action.
            if not await refresh_selected_scope(target):
                break
            loc = await live_field(target, f)
            if not await choice_exposed(loc) or not await loc.is_enabled():
                continue
            if not await loc.is_checked():
                await set_choice(target, loc, True)
            if await loc.is_checked():
                # Keep the proof for later required-field verification.
                f.attrs['required'] = True
                LOG.info('required consent recovered from validation name=%s', f.attrs.get('name', ''))
        except Exception as exc:
            LOG.info('consent validation recovery unavailable: %s', type(exc).__name__)


async def fill_target(target, identity):
    for f in target.fields:
        a = f.attrs
        loc = await live_field(target, f)
        kind = f.kind
        try:
            if not await loc.is_visible() and not (
                kind == 'choice' and await choice_exposed(loc)
            ):
                continue
            if kind == 'choice':
                label = words(
                    ' '.join(str(a.get(k, '')) for k in ('label', 'aria', 'name', 'id'))
                )
                if await handle_consent_choice(target, f, loc):
                    continue
                if a['tag'] == 'select' and re.search(r'contact|preferred', label):
                    opt = next(
                        (
                            o
                            for o in a['options']
                            if not o['disabled'] and 'email' in words(o['text'])
                        ),
                        None,
                    )
                    if opt:
                        await loc.select_option(opt['value'], timeout=2000)
                        continue
                    if re.search(
                        r'preferred contact|contact method|contact preference', label
                    ):
                        opt = next(
                            (
                                o
                                for o in a['options']
                                if not o['disabled']
                                and words(o['text']) in ('phone', 'telephone', 'call')
                            ),
                            None,
                        )
                        if opt:
                            await loc.select_option(opt['value'], timeout=2000)
                            continue
                if (
                    a['tag'] == 'select'
                    and a.get('required')
                    and re.search(
                        r'\b(?:department|send (?:my|your) message to|message to)\b',
                        label,
                    )
                ):
                    opt = next(
                        (
                            o
                            for o in a['options']
                            if not o['disabled'] and words(o['text']) == 'sales'
                        ),
                        None,
                    )
                    if opt:
                        await loc.select_option(opt['value'], timeout=2000)
                        continue
                if (
                    a['type'] == 'radio'
                    and 'email' in label
                    and re.search(r'contact|preferred|method', label)
                    and not re.search(r'newsletter|marketing|promot', label)
                ):
                    await loc.check(timeout=2000)
                    continue
                if (
                    a['type'] == 'checkbox'
                    and words(a.get('label', '') or a.get('aria', '')) == 'email'
                    and not re.search(
                        r'consent|marketing|promot|newsletter|terms', label
                    )
                ):
                    # Explicit contact-method choice in a scoped inquiry form.
                    group = await loc.evaluate(
                        "e=>e.closest('fieldset,[role=group],section,div')?.parentElement?.innerText||''"
                    )
                    if re.search(r'preferred contact|contact method', group, re.I):
                        await loc.check(timeout=2000)
                # Never choose arbitrary non-consent options.
                continue
            value = field_value(kind, identity)
            if not value:
                continue
            if not a['readonly']:
                # Only fill if needed; rewriting a valid controlled input can reset a sibling.
                current = await loc.input_value(timeout=2000)
                if matches_value(kind, current, value):
                    target.filled.append(kind)
                    continue
                await loc.fill(value, timeout=3000)
                await loc.blur(timeout=2000)
            loc = await live_field(target, f)
            actual = await loc.input_value(timeout=2000)
            if not matches_value(kind, actual, value) and not a['readonly']:
                await loc.fill('', timeout=2000)
                await loc.press_sequentially(value, delay=10, timeout=3000)
                await loc.blur(timeout=2000)
                actual = await loc.input_value(timeout=2000)
            if matches_value(kind, actual, value):
                target.filled.append(kind)
            else:
                target.problems.append(f'{kind}: value mismatch')
        except Exception as exc:
            LOG.info('field fill failed kind=%s reason=%s', kind, str(exc)[:1800])
            target.problems.append(f'{kind}: could not fill')
    await recover_required_consent(target)
    return target


async def replay_identity_fields(target, identity):
    for f in target.fields:
        value = field_value(f.kind, identity)
        if not value or f.attrs.get('readonly'):
            continue
        try:
            loc = await live_field(target, f)
            if not await loc.is_visible() or not await loc.is_editable():
                continue
            state = await loc.evaluate(
                "e=>({value:e.value||'',valid:(!e.validity||e.validity.valid)&&e.getAttribute('aria-invalid')!=='true'})"
            )
            if state['valid'] and matches_value(f.kind, state['value'], value):
                continue
            await loc.fill('', timeout=1500)
            await loc.press_sequentially(value, delay=15, timeout=3000)
            await loc.blur(timeout=1500)
            if f.kind == 'phone':
                digits = re.sub(r'\D', '', value)
                if len(digits) == 10:
                    for variant in (f'({digits[:3]}) {digits[3:6]}-{digits[6:]}', f'{digits[:3]}-{digits[3:6]}-{digits[6:]}'):
                        state = await loc.evaluate("e=>({value:e.value||'',valid:(!e.validity||e.validity.valid)&&e.getAttribute('aria-invalid')!=='true'})")
                        if state['valid'] and matches_value('phone', state['value'], value):
                            break
                        await loc.fill(variant, timeout=1500)
                        await loc.blur(timeout=1500)
                    LOG.info('phone repair inspected native and aria validity; identity unchanged')
            LOG.info('keyboard field repair kind=%s', f.kind)
        except Exception as exc:
            LOG.info(
                'keyboard field repair kind=%s error=%s', f.kind, type(exc).__name__
            )

    await recover_required_consent(target)


async def required_problems(target, identity):
    from .browser import frame_visible

    if not await frame_visible(target.frame):
        return ['selected inquiry frame is not visible']
    if not await refresh_selected_scope(target):
        return ['selected inquiry scope disappeared or is ambiguous']
    if target.selected_vdp and not await target_matches_vehicle(
        target, target.selected_vdp, target.selected_ids
    ):
        return ['selected vehicle context changed']
    problems = []
    verified = set()
    for f in target.fields:
        loc = await live_field(target, f)
        a = f.attrs
        try:
            if not await loc.is_visible() and not (
                f.kind == 'choice' and await choice_exposed(loc)
            ):
                if field_value(f.kind, identity) and await loc.count() == 0:
                    problems.append(f'{f.kind}: field disappeared')
                continue
            state = await loc.evaluate(
                '''e=>({value:e.value||'',required:!!e.required||e.getAttribute('aria-required')==='true',valid:e.validity?e.validity.valid:true,checked:!!e.checked,type:e.type||'',ariaInvalid:e.getAttribute('aria-invalid')==='true',validationMessage:e.validationMessage||'',validityFlags:e.validity?['valueMissing','typeMismatch','patternMismatch','tooLong','tooShort','rangeUnderflow','rangeOverflow','stepMismatch','badInput','customError'].filter(k=>e.validity[k]):[],radioSelected:e.type==='radio'&&!![...(e.form?.elements||e.getRootNode().querySelectorAll('input[type=radio]'))].find(x=>x.type==='radio'&&x.name===e.name&&x.checked)})'''
            )
            expected = field_value(f.kind, identity)
            if expected and matches_value(f.kind, state['value'], expected):
                verified.add(f.kind)
                if f.kind not in target.filled:
                    target.filled.append(f.kind)
            elif expected:
                problems.append(f'{f.kind}: identity not verified')
            label, is_consent, marketing = (
                consent_details(a) if f.kind == 'choice' else ('', False, False)
            )
            required_consent = bool(is_consent and await consent_required(loc, a))
            if (
                state['required']
                or required_consent
                or (a.get('required') and state['type'] not in ('checkbox', 'radio'))
            ):
                if state['type'] == 'radio':
                    ok = state['radioSelected']
                elif state['type'] == 'checkbox':
                    ok = state['checked']
                else:
                    ok = bool(state['value'].strip())
                if not ok:
                    problems.append(f'{f.kind}: required field unresolved')
                    LOG.info(
                        'required field unresolved kind=%s name=%s label=%s',
                        f.kind,
                        a.get('name', ''),
                        a.get('label', ''),
                    )
                # A non-empty, valid prefilled site field is not a reason to reject.
                # We still never invent a value for an empty unknown field.
            if is_consent and marketing and not required_consent:
                if state['type'] == 'radio' and a.get('name'):
                    for q in target.fields:
                        if (
                            q.attrs.get('type') == 'radio'
                            and q.attrs.get('name') == a['name']
                        ):
                            if await consent_required(
                                await live_field(target, q), q.attrs
                            ):
                                required_consent = True
                                break
                if not required_consent:
                    selected_yes = (
                        (state['checked'] and not CONSENT_DECLINE.search(label))
                        if state['type'] == 'checkbox'
                        else False
                    )
                    if state['type'] == 'radio' and state['checked']:
                        selected_yes = (
                            consent_option(a.get('label', '') or a.get('aria', ''))
                            != 'no'
                        )
                    if a.get('tag') == 'select' and state['value']:
                        selected_yes = any(
                            o['value'] == state['value']
                            and consent_option(o['text']) != 'no'
                            and not re.match(
                                r'^(?:select|choose|please select|please choose)',
                                words(o['text']),
                            )
                            for o in a.get('options', [])
                        )
                    if selected_yes:
                        problems.append(
                            'choice: optional marketing consent remains selected'
                        )
            if not state['valid'] or state['ariaInvalid']:
                problems.append(f'{f.kind}: validation error')
                # Capture why a field failed before recovery destroys the DOM. Never log its value.
                msg = str(state.get('validationMessage', ''))
                for secret in (identity.email, identity.phone):
                    if secret:
                        msg = re.sub(re.escape(secret), '[redacted]', msg, flags=re.I)
                LOG.info(
                    'field validation kind=%s native_valid=%s aria_invalid=%s flags=%s message=%r',
                    f.kind,
                    state['valid'],
                    state['ariaInvalid'],
                    state.get('validityFlags', []),
                    msg[:200],
                )
        except Exception:
            problems.append(f'{f.kind}: field disappeared or inaccessible')
    if not ('name' in verified or {'first_name', 'last_name'} <= verified):
        problems.append('Test Lead name not verified')
    if not ({'email', 'phone'} & verified):
        problems.append('test contact not verified')
    return list(dict.fromkeys(problems))


async def prepare_lead(page, identity, budget_s=30, exclude_sources=()):
    target = await discover_lead(
        page, budget_s=budget_s, exclude_sources=exclude_sources
    )
    if target is None:
        return None
    # One fill pass. submit_inquiry owns the one readiness decision and any
    # selective field repair. Do not close overlays after selecting this form.
    await fill_target(target, identity)
    _TARGETS[page] = target
    _TARGETS[target.page] = target
    return target


async def fill_fields(page, identity):
    target = await prepare_lead(page, identity)
    return (
        (
            target.filled,
            f'{"form" if target.native else "container"} score={target.score}',
        )
        if target
        else ([], 'no_form_found')
    )
