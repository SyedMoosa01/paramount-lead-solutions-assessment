"""Provider-neutral inventory discovery. Unknown condition is deferred to VDP validation."""
import asyncio
import gzip
import io
import heapq
import urllib.robotparser
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from urllib.parse import unquote, parse_qs, parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from playwright.async_api import Page
from .browser import AccessRestricted,ensure_document_access

# The only runtime dependency is Playwright. All discovery is local and deterministic.

LOG = logging.getLogger(__name__)
VIN = re.compile(r"(?<![A-Z0-9])(?=[A-HJ-NPR-Z0-9]{0,16}\d)(?=[A-HJ-NPR-Z0-9]{0,16}[A-HJ-NPR-Z])[A-HJ-NPR-Z0-9]{17}(?![A-Z0-9])", re.I)
YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
NEW = re.compile(r"\b(?:new|brand new)\b", re.I)
USED = re.compile(r"\b(?:used|pre[ -]?owned|certified pre[ -]?owned|cpo)\b", re.I)
STOCK = re.compile(r"\b(?:inventory|vehicles?|cars?|trucks?|suvs?|stock)\b", re.I)
DETAIL = re.compile(r"\b(?:view (?:vehicle |full )?details|vehicle details|view vehicle)\b", re.I)
OFFTOPIC = re.compile(r"\b(?:service|parts|finance|financing|trade[ -]?in|careers|blog|news|privacy|accessories|research|compare|specials?|offers?|incentives?)\b", re.I)
PRICE = re.compile(r"(?:\$\s*[\d,]+|\bMSRP\b)", re.I)

@dataclass
class InventoryCandidate:
    href: str
    text: str
    source: str
    score: float

@dataclass
class Evidence:
    condition: str
    links: tuple[str, ...]
    listing: bool
    reason: str
    new_links: tuple[str, ...] = ()
    used_links: tuple[str, ...] = ()
    detail_actions: int = 0
    new_collection: bool = False
    weak_listing: bool = False
    card_vins: tuple[str, ...] = ()

@dataclass(frozen=True)
class DiscoveryLimits:
    total_seconds: float = 75.0
    sitemap_seconds: float = 10.0
    sitemap_requests: int = 24
    sitemap_bytes: int = 52_428_800
    max_depth: int = 3
    crawl_pages: int = 12
    navigation_seconds: float = 7.0
    candidate_attempts: int = 16
    settle_seconds: float = 2.5

@dataclass
class SitemapResult:
    candidates: list[InventoryCandidate] = field(default_factory=list)
    seeds: list[str] = field(default_factory=list)
    robots: object = None
    blocked: bool = False
    vehicle_pages: dict[str, list[str]] = field(default_factory=dict)

# Handoff from inventory discovery to the vehicle stage. This is Python state,
# not page-injected data; nothing is sent to the dealership.
from weakref import WeakKeyDictionary
_HANDOFF = WeakKeyDictionary()
_SITEMAP_VEHICLES = WeakKeyDictionary()

def sitemap_vehicle_pages(page):
    return _SITEMAP_VEHICLES.get(page,{})

def inventory_handoff(page):
    return _HANDOFF.get(page)



def norm(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()


def url_key(url):
    p = urlsplit(url)
    # Remove only well-known tracking parameters; retain filters/vehicle IDs.
    pairs = [(k,v) for k,v in parse_qsl(p.query, keep_blank_values=True)
             if not (k.lower().startswith('utm_') or k.lower() in
                     ('gclid','fbclid','msclkid','intcmp'))]
    fragment=p.fragment if p.fragment.startswith(('/', '!/')) else ''
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path or '/', urlencode(pairs), fragment))


def web_url(base, href):
    if not href or not isinstance(href,str) or (href.startswith('#') and not href.startswith(('#/','#!/'))):
        return ''
    try:
        u = urljoin(base, href.strip())
        p = urlsplit(u)
        return urlunsplit((p.scheme,p.netloc,p.path or '/',p.query,p.fragment if p.fragment.startswith(('/', '!/')) else '')) if p.scheme in ('http', 'https') and p.hostname and not p.username else ''
    except ValueError:
        return '' 


def same_site(a, b):
    def host(s):
        h = (urlsplit(s).hostname or '').lower()
        return h[4:] if h.startswith('www.') else h
    return bool(host(a)) and host(a) == host(b)


def words(s):
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def route_condition(url):
    p = urlsplit(url)
    query = parse_qs(p.query)
    for k, vals in query.items():
        if words(k) in ('condition', 'type', 'vehicletype', 'vehiclecondition', 'vehicle type', 'vehicle condition', 'stocktype'):
            for v in vals:
                if NEW.fullmatch(words(v)):
                    return 'NEW'
                if USED.fullmatch(words(v)):
                    return 'USED'
    path = words(p.path+' '+p.fragment)
    if re.search(r'\b(?:searchnew|newinventory|newvehicles|newcars)\b', path):
        return 'NEW'
    if re.search(r'\b(?:searchused|usedinventory|usedvehicles|usedcars)\b', path):
        return 'USED'
    if NEW.search(path) and not USED.search(path):
        return 'NEW'
    if USED.search(path) and not NEW.search(path):
        return 'USED'
    return 'UNKNOWN'


def vehicle_url(url):
    p = urlsplit(url)
    return bool(VIN.search(p.path + '?' + p.query + '#' + p.fragment) or
                re.search(r'(?:^|[-_/])(?:19|20)\d{2}[-_/][a-z]+[-_/][a-z0-9]+', p.path+' '+p.fragment, re.I))


def score_inventory_link(href, text, source=''):
    p = urlsplit(href)
    path = words(p.path)
    label = words(text)
    score = 0.0
    if route_condition(href) == 'NEW': score += 6
    if NEW.search(label) and STOCK.search(label): score += 6
    elif label in ('new', 'shop new'): score += 4
    if STOCK.search(path) or STOCK.search(label): score += 3
    if 'nav' in source or 'header' in source: score += 2
    if route_condition(href) == 'USED' or (USED.search(label) and not NEW.search(label)): score -= 12
    if OFFTOPIC.search(path) or OFFTOPIC.search(label): score -= 7
    if vehicle_url(href): score -= 15
    if not p.path.strip('/') and not p.query: score -= 6
    if p.query: score -= 1
    return score


# One DOM snapshot per frame: include open shadow roots, visible listing context,
# actual destination links, scoped headings and explicit active condition filters.
SNAPSHOT = r"""() => {
 const out={links:[],headings:[],primaryHeadings:[],selected:[],json:[],embedded:[],actions:[],details:[],text:'',title:document.title||''};
 const visible=e=>!!(e.getClientRects().length && getComputedStyle(e).visibility!=='hidden');
 const label=e=>[e.innerText||'',e.getAttribute('aria-label')||'',e.getAttribute('title')||''].filter(Boolean).join(' ').trim();
 const chrome=e=>!!e.closest('header,nav,footer,[role=navigation],[role=banner],[role=contentinfo]');
 const visit=root=>{
  for(const a of root.querySelectorAll('a[href]')){
   const card=a.closest('article,li,[data-vin],[data-stock],[class*="vehicle" i],[class*="card" i],[class*="result" i]');
   out.links.push({href:a.getAttribute('href'),text:label(a),nav:!!a.closest('header,nav,[role=navigation]'),chrome:chrome(a),visible:visible(a),context:card?(card.innerText||'').slice(0,900):'',vin:card?(card.getAttribute('data-vin')||''):'',condition:card?(card.getAttribute('data-condition')||card.getAttribute('data-vehicle-condition')||card.getAttribute('data-type')||''):''});
  }
  for(const e of root.querySelectorAll('h1,h2,[role=heading]')) if(!chrome(e)&&visible(e)) {out.headings.push(label(e)); if(e.tagName==='H1'||e.getAttribute('aria-level')==='1') out.primaryHeadings.push(label(e));}
  for(const e of root.querySelectorAll('[aria-selected=true],[aria-pressed=true],input:checked,select')){
   if(chrome(e)||!visible(e)) continue;
   let s=e.tagName==='SELECT'?(e.selectedOptions[0]?.textContent||''): [label(e),e.value||'',...(Array.from(e.labels||[]).map(x=>x.innerText))].join(' ');
   out.selected.push(s.trim());
  }
  for(const e of root.querySelectorAll('[itemprop="itemCondition"],dt,th,[data-vehicle-condition]')) {
   if(chrome(e)) continue;
   if(e.getAttribute('itemprop')==='itemCondition') out.details.push('Condition: '+(e.getAttribute('content')||e.getAttribute('href')||label(e)));
   else if(/^(?:condition|vehicle condition|stock type)$/i.test(label(e).replace(/:$/,''))) out.details.push('Condition: '+label(e.nextElementSibling||e));
  }
  for(const e of root.querySelectorAll('script[type="application/ld+json"]')) out.json.push((e.textContent||'').slice(0,500000));
  for(const e of root.querySelectorAll('script[type="application/json"]')) out.embedded.push((e.textContent||'').slice(0,500000));
  for(const e of root.querySelectorAll('script:not([src]):not([type="application/json"]):not([type="application/ld+json"])')) {
   const t=e.textContent||'';
   if(/(?:__INITIAL_STATE__|__PRELOADED_STATE__|__NEXT_DATA__|__NUXT__|__APOLLO_STATE__)\s*=/.test(t)) out.embedded.push(t.slice(0,500000));
  }
  for(const e of root.querySelectorAll('button,[role=button]')) {
   if(chrome(e)||!visible(e)||!/(?:view (?:vehicle |full )?details|vehicle details|view vehicle)/i.test(label(e))) continue;
   const card=e.closest('article,li,[data-vin],[data-stock],[class*="vehicle" i],[class*="card" i],[class*="result" i]');
   if(card) out.actions.push({text:label(e),context:(card.innerText||'').slice(0,900),vin:card.getAttribute('data-vin')||'',condition:card.getAttribute('data-condition')||card.getAttribute('data-vehicle-condition')||''});
  }
  for(const e of root.querySelectorAll('*')) if(e.shadowRoot) visit(e.shadowRoot);
 };
 visit(document);
 out.text=(document.querySelector('main,[role=main]')?.innerText||document.body?.innerText||'').slice(0,24000);
 return out;
}"""


async def snapshots(page):
    out = []
    for frame in list(page.frames):
        try:
            snap = await frame.evaluate(SNAPSHOT)
            snap['base'] = frame.url if frame.url.startswith(('http://','https://')) else page.url
            out.append(snap)
        except Exception as exc:
            LOG.debug('frame snapshot unavailable: %s', exc)
    return out


def json_nodes(data):
    stack = [data]
    for _ in range(15000):
        if not stack: break
        n = stack.pop()
        if isinstance(n, dict):
            yield n
            stack.extend(n.values())
        elif isinstance(n, list):
            stack.extend(n)


def structured_nodes(snap):
    for raw in (snap.get('json', []) + snap.get('embedded', []) + snap.get('network', []))[:40]:
        try:
            if not isinstance(raw,str):
                data=raw
            else:
                try: data=json.loads(raw)
                except ValueError:
                    match=re.search(r'(?:__INITIAL_STATE__|__PRELOADED_STATE__|__NEXT_DATA__|__NUXT__|__APOLLO_STATE__)\s*=\s*',raw)
                    if not match: continue
                    data,_=json.JSONDecoder().raw_decode(raw[match.end():].lstrip())
            yield from json_nodes(data)
        except (TypeError, ValueError, RecursionError):
            continue


def scoped_condition(value):
    s = re.sub(r'\s+\d+$','',words(value))
    if re.fullmatch(r'(?:new(?: condition| vehicles?| inventory| cars?| trucks?| suvs?)?|newcondition)', s):
        return 'NEW'
    if re.fullmatch(r'(?:used(?: condition| vehicles?| inventory| cars?| trucks?| suvs?)?|usedcondition|pre owned(?: vehicles?| inventory)?|certified pre owned(?: vehicles?| inventory)?)', s):
        return 'USED'
    return 'UNKNOWN'


def record_condition(node):
    for k,v in node.items():
        if isinstance(v,str) and words(k) in ('itemcondition','condition','vehiclecondition','stocktype','item condition','vehicle condition','stock type'):
            condition=scoped_condition(v.rsplit('/',1)[-1])
            if condition!='UNKNOWN': return condition
    return 'UNKNOWN'


def vehicle_record(node):
    kind=words(str(node.get('@type','')))
    keys={str(k).lower() for k in node}
    return bool(re.search(r'\b(vehicle|car|truck|motorcycle)\b',kind) or
                keys.intersection(('vin','vehicleidentificationnumber')) or
                ({'year','make','model'} <= keys and keys.intersection(('price','msrp','url','vdpurl','detailurl','condition'))))


def inspect_evidence(url, snaps):
    links=set(); card_links=set(); new_links=set(); used_links=set(); collection_data=False
    card_vins=set(); used_vins=set()
    explicit_new=explicit_used=0
    listing_heading=False; actions=0
    for snap in snaps:
        base=snap.get('base') or url
        for a in snap.get('links',[]):
            if a.get('chrome') or not a.get('visible',True): continue
            href=web_url(base,a.get('href',''))
            if not href or url_key(href)==url_key(url): continue
            context=norm(a.get('context')); label=norm(a.get('text'))
            # A real VIN or model-year / price context is stronger than a generic CSS class.
            card=bool(VIN.search(str(a.get('vin') or '')+' '+context) or (YEAR.search(context) and PRICE.search(context)))
            if not (vehicle_url(href) or (DETAIL.search(label) and card) or (card and YEAR.search(label))): continue
            if OFFTOPIC.search(words(urlsplit(href).path)): continue
            links.add(href)
            if card:
                card_links.add(href)
                vins={m.group(0).upper() for m in VIN.finditer(str(a.get('vin',''))+' '+context+' '+href)}
                if scoped_condition(a.get('condition',''))=='USED': used_vins.update(vins)
                else: card_vins.update(vins)
            c=scoped_condition(a.get('condition',''))
            if c=='NEW': new_links.add(href)
            if c=='USED': used_links.add(href)
        for a in snap.get('actions',[]):
            if VIN.search(str(a.get('vin',''))+' '+str(a.get('context',''))) or (YEAR.search(a.get('context','')) and PRICE.search(a.get('context',''))):
                actions+=1
                vins={m.group(0).upper() for m in VIN.finditer(str(a.get('vin',''))+' '+str(a.get('context','')))}
                if len(vins)==1:
                    if scoped_condition(a.get('condition',''))=='USED': used_vins.update(vins)
                    else: card_vins.update(vins)
        for heading in snap.get('headings',[]):
            h=words(heading)
            if STOCK.search(h) and not YEAR.search(h): listing_heading=True
        for heading in snap.get('primaryHeadings',[]):
            h=words(heading)
            if STOCK.search(h) and not YEAR.search(h):
                if NEW.search(h) and not USED.search(h): explicit_new+=1
                if USED.search(h) and not NEW.search(h): explicit_used+=1
        for selected in snap.get('selected',[]):
            condition=scoped_condition(selected)
            explicit_new+=condition=='NEW'; explicit_used+=condition=='USED'
        for node in structured_nodes(snap):
            if 'itemlist' in str(node.get('@type','')).lower() and node.get('itemListElement'): collection_data=True
            if not vehicle_record(node): continue
            c=record_condition(node)
            # Only associate conditions with an actual record or its detail URL.
            lower={str(k).lower():v for k,v in node.items()}
            href=next((lower[k] for k in ('vdpurl','detailurl','vehicleurl','url') if isinstance(lower.get(k),str)),None)
            resolved=web_url(base,href)
            if resolved and url_key(resolved)!=url_key(url):
                links.add(resolved)
                if c=='NEW': new_links.add(resolved)
                if c=='USED': used_links.add(resolved)
    # Collection-level condition and individual vehicle condition are independent.
    new_collection=bool(explicit_new and not explicit_used)
    conflict=new_links & used_links
    new_links-=conflict; used_links-=conflict
    # A used card in a mixed collection does not make the entire page used.
    # A mixed listing may contain a verified new car, but that does not make every car new.
    if used_links and not (links-used_links): explicit_used+=1
    condition=('NEW_CONFIRMED' if (new_collection or (new_links and links<=new_links)) and not explicit_used and not used_links else
               'USED_CONFIRMED' if explicit_used and not explicit_new and not new_links else 'UNKNOWN')
    new_collection=new_collection and not used_links and not conflict
    path=words(urlsplit(url).path)
    route_hint=route_condition(url)=='NEW' or bool(STOCK.search(path)) or 'searchnew' in path
    strong_listing=bool(((links or actions) and (listing_heading or route_hint or collection_data)) or len(card_links)>=2 or actions>=2)
    # One genuine card on an unfamiliar route is useful evidence, but a weak
    # candidate is deferred until all stronger inventory sources have been tried.
    weak_listing=bool(not strong_listing and (card_links or actions) and not OFFTOPIC.search(path))
    listing=strong_listing or weak_listing
    if vehicle_url(url) or condition=='USED_CONFIRMED': listing=False
    return Evidence(condition,tuple(sorted(links)),listing,
        f'condition={condition}; unique_vehicle_links={len(links)}; card_links={len(card_links)}; detail_actions={actions}; listing_heading={listing_heading}; route_hint={route_hint}; weak_listing={weak_listing}',
        tuple(sorted(new_links)),tuple(sorted(used_links)),actions,new_collection,weak_listing,tuple(sorted(card_vins-used_vins)))


def parse_sitemap(body:bytes,max_bytes:int):
    """Bounded gzip decoding; parse only sitemap loc entries, not image/video URLs."""
    if len(body)>max_bytes: raise ValueError('sitemap exceeds byte budget')
    if body.startswith(b'\x1f\x8b'):
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as f:
            body=f.read(max_bytes+1)
    if len(body)>max_bytes: raise ValueError('expanded sitemap exceeds byte budget')
    if re.search(br'<!\s*(DOCTYPE|ENTITY)',body,re.I): raise ValueError('unexpected XML declaration')
    doc=ET.fromstring(body)
    name=lambda e:e.tag.split('}')[-1]
    kind=name(doc)
    if kind not in ('sitemapindex','urlset'): raise ValueError('not a sitemap')
    child='sitemap' if kind=='sitemapindex' else 'url'
    locs=[]
    for entry in doc:
        if name(entry)!=child: continue
        for node in entry:
            if name(node)=='loc' and node.text: locs.append(node.text.strip()); break
    return kind=='sitemapindex',locs


def crawl_score(url,label=''):
    """Relevance controls visit order, not eligibility. Unknown paths remain discoverable."""
    if vehicle_url(url): return -100
    p=urlsplit(url); path=words(p.path); label=words(label)
    if re.search(r'\.(?:pdf|jpg|jpeg|png|gif|svg|css|js|ico|zip|mp4|webp|xml|gz|woff2?)$',p.path,re.I): return -100
    if re.search(r'\b(?:login|logout|account|cart|checkout|credit|finance|financing|trade in|privacy|careers)\b',path+' '+label): return -100
    if route_condition(url)=='USED' and not NEW.search(label): return -100
    score=score_inventory_link(url,label,'crawl')
    if re.search(r'\b(shop|browse|showroom|models|search|buy|explore)\b',path+' '+label): score+=4
    if OFFTOPIC.search(path): score-=8
    if p.query: score-=2
    return score


async def sitemap_candidates(page,home,limits=None,deadline=None):
    limits=limits or DiscoveryLimits()
    end=min(deadline or float('inf'),time.monotonic()+limits.sitemap_seconds)
    root=urlunsplit((*urlsplit(home)[:2],'','',''))
    result=SitemapResult(); queue=[]; seen=set(); requests=0; seed_scores={}
    def remaining_ms(): return max(1,min(3000,int((end-time.monotonic())*1000)))
    try:
        response=await page.request.get(root+'/robots.txt',timeout=remaining_ms())
        requests+=1
        if response.status in (401,403,429):
            LOG.info('robots request restricted HTTP %s; sitemap skipped',response.status)
            result.blocked=True
            return result
        elif response.ok:
            text=await response.text()
            rp=urllib.robotparser.RobotFileParser(); rp.parse(text.splitlines()); result.robots=rp
            for href in re.findall(r'^\s*sitemap:\s*(\S+)',text,re.I|re.M):
                u=web_url(home,href)
                if u and same_site(home,u): queue.append(u)
    except Exception as exc: LOG.debug('robots unavailable: %s',exc)
    queue.append(root+'/sitemap.xml')
    while queue and requests<limits.sitemap_requests and time.monotonic()<end:
        url=queue.pop(0)
        if url in seen or not same_site(home,url): continue
        seen.add(url); requests+=1
        try:
            response=await page.request.get(url,timeout=remaining_ms())
            if response.status in (401,403,429):
                LOG.info('sitemap request restricted HTTP %s: %s',response.status,url)
                if response.status==429: break
                continue
            if not response.ok or not same_site(home,response.url): continue
            size=response.headers.get('content-length','')
            if size.isdigit() and int(size)>limits.sitemap_bytes: continue
            is_index,locs=parse_sitemap(await response.body(),limits.sitemap_bytes)
            LOG.info('sitemap %s type=%s entries=%d',url,'index' if is_index else 'urls',len(locs))
            for raw in locs:
                href=web_url(url,raw)
                if not href or not same_site(home,href): continue
                if is_index:
                    if href not in seen: queue.append(href)
                    continue
                if vehicle_url(href) and route_condition(href)!='USED' and (not result.robots or result.robots.can_fetch('*',href)):
                    vins={m.group(0).upper() for m in VIN.finditer(unquote(urlsplit(href).path+'?'+urlsplit(href).query))}
                    if len(vins)==1 and len(result.vehicle_pages)<10000:
                        vin=next(iter(vins)); urls=result.vehicle_pages.setdefault(vin,[])
                        if href not in urls and len(urls)<3: urls.append(href)
                score=crawl_score(href)
                if score<=-100: continue
                # Keep best seed candidates without keeping an entire huge site in memory.
                seed_scores[href]=score
                if score_inventory_link(href,'','sitemap')>=4:
                    result.candidates.append(InventoryCandidate(href,'','sitemap',score_inventory_link(href,'','sitemap')))
            queue=sorted(set(queue)-seen,key=lambda x:(not bool(re.search(r'inventory|vehicle|page|new',x,re.I)),x))
            if len(seed_scores)>2000:
                seed_scores=dict(sorted(seed_scores.items(),key=lambda item:-item[1])[:1000])
        except Exception as exc: LOG.debug('sitemap unavailable %s: %s',url,exc)
    result.seeds=sorted(seed_scores,key=lambda u:-seed_scores[u])[:200]
    result.candidates=ranked(result.candidates)[:100]
    LOG.info('sitemap summary requests=%d documents=%d candidates=%d crawl_seeds=%d',requests,len(seen),len(result.candidates),len(result.seeds))
    return result


def from_snapshots(home,snaps):
    found=[]
    for s in snaps:
        for a in s.get('links',[]):
            href=web_url(s.get('base') or home,a.get('href',''))
            if not href or vehicle_url(href): continue
            source='header-nav' if a.get('nav') else 'dom'
            label=a.get('text',''); score=score_inventory_link(href,label,source)
            if score>=3 and (same_site(home,href) or (a.get('nav') and score>=9)):
                found.append(InventoryCandidate(href,label,source,score))
        for node in structured_nodes(s):
            for key,raw in node.items():
                if str(key).lower() not in ('inventoryurl','newinventoryurl','listingurl','searchurl','collectionurl'): continue
                if not isinstance(raw,str): continue
                href=web_url(s.get('base') or home,raw)
                if href and same_site(home,href) and not vehicle_url(href):
                    found.append(InventoryCandidate(href,str(key),'structured',max(3,score_inventory_link(href,str(key),'structured')+2)))
    return found


def ranked(candidates):
    unique={}
    for c in candidates:
        key=url_key(c.href)
        if key not in unique or c.score>unique[key].score: unique[key]=c
    return sorted(unique.values(),key=lambda c:-c.score)


def crawl_links(home,snaps):
    out={}
    for s in snaps:
        for a in s.get('links',[]):
            u=web_url(s.get('base') or home,a.get('href',''))
            if not u or not same_site(home,u) or u==url_key(home): continue
            score=crawl_score(u,a.get('text',''))
            if score<=-100: continue
            if a.get('nav'): score+=2
            out[u]=max(out.get(u,-100),score)
    return sorted(out.items(),key=lambda item:-item[1])


class PublicJSONObserver:
    """Read only normal page-loaded GET JSON; no invented API calls or replay."""
    def __init__(self,page):
        self.page=page; self.records=[]; self.tasks=set(); self.count=0; self.bytes=0
        self.callback=self._event
    def _event(self,response):
        if self.count>=12: return
        try:
            if response.request.method!='GET' or response.request.resource_type not in ('xhr','fetch') or response.status!=200: return
            headers=response.headers
            if 'json' not in headers.get('content-type','').lower(): return
            length=headers.get('content-length','')
            if length.isdigit() and int(length)>1_000_000: return
            self.count+=1
            task=asyncio.create_task(self._read(response)); self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        except Exception: pass
    async def _read(self,response):
        try:
            body=await response.body()
            if len(body)>1_000_000 or self.bytes+len(body)>3_000_000: return
            self.bytes+=len(body)
            # Keep only vehicle-specific public records or explicit collection references.
            for node in json_nodes(json.loads(body)):
                if vehicle_record(node):
                    clean={k:v for k,v in node.items() if str(k).lower() in ('@type','vin','vehicleidentificationnumber','year','make','model','price','msrp','condition','itemcondition','vehiclecondition','stocktype','url','vdpurl','detailurl','vehicleurl') and isinstance(v,(str,int,float))}
                    if clean: self.records.append(clean)
                    if len(self.records)>=300: return
        except Exception: pass
    async def __aenter__(self):
        self.page.on('response',self.callback); return self
    async def __aexit__(self,*args):
        self.page.remove_listener('response',self.callback)
        for task in list(self.tasks): task.cancel()
        if self.tasks: await asyncio.gather(*list(self.tasks),return_exceptions=True)


async def evidence_snapshots(page,observer=None):
    snaps=await snapshots(page)
    if observer and observer.records:
        snaps.append({'base':page.url,'network':list(observer.records)})
    return snaps


async def collect_inventory_candidates(page):
    home=page.url
    sm=await sitemap_candidates(page,home)
    return ranked(sm.candidates+from_snapshots(home,await snapshots(page)))


async def navigate_candidate(page,url,seconds=7):
    response=await page.goto(url,wait_until='domcontentloaded',timeout=max(1,int(seconds*1000)))
    await ensure_document_access(page,response)
    if response and response.status>=400:
        return False,f'HTTP {response.status}'
    return True,''


async def wait_evidence(page,seconds=2.5,observer=None):
    deadline=time.monotonic()+seconds
    snaps=await evidence_snapshots(page,observer)
    evidence=inspect_evidence(page.url,snaps)
    while not evidence.listing and time.monotonic()<deadline:
        await asyncio.sleep(min(.35,max(0,deadline-time.monotonic())))
        snaps=await evidence_snapshots(page,observer)
        evidence=inspect_evidence(page.url,snaps)
    return evidence,snaps


async def apply_new_filter(page):
    # Only real condition controls, scoped away from navigation and unrelated dialogs.
    for frame in list(page.frames):
        try:
            for control in (frame.get_by_role('tab',name=re.compile(r'^new(?: vehicles?)?$',re.I)),frame.get_by_role('radio',name=re.compile(r'^new(?: vehicles?)?$',re.I)),frame.get_by_role('checkbox',name=re.compile(r'^new(?: vehicles?)?$',re.I))):
                for i in range(min(await control.count(),3)):
                    el=control.nth(i)
                    if not await el.is_visible(): continue
                    if await el.evaluate("e=>!!e.closest('header,nav,footer,[role=dialog]')"): continue
                    if await el.get_attribute('aria-selected')=='true' or await el.get_attribute('aria-checked')=='true' or await el.evaluate('e=>!!e.checked'): return False
                    await el.click(timeout=1200); return True
            selects=frame.locator('select')
            for i in range(min(await selects.count(),12)):
                el=selects.nth(i)
                if not await el.is_visible(): continue
                opts=await el.locator('option').evaluate_all("es=>es.map(e=>({text:e.textContent.trim(),value:e.value}))")
                if not any(scoped_condition(o['text'])=='USED' for o in opts): continue
                for o in opts:
                    if scoped_condition(o['text'])=='NEW':
                        if await el.input_value()==o['value']: return False
                        await el.select_option(value=o['value'],timeout=1200); return True
        except Exception as exc: LOG.debug('condition filter unavailable: %s',exc)
    return False


async def inspect_page(page,url,limits,seconds,already_loaded=False):
    """Returns evidence AND discovered links, even if the page isn't an inventory."""
    async with PublicJSONObserver(page) as observer:
        if not already_loaded:
            ok,reason=await navigate_candidate(page,url,min(limits.navigation_seconds,seconds))
            if not ok: return Evidence('UNKNOWN',(),False,reason),[]
        e,snaps=await wait_evidence(page,min(limits.settle_seconds,max(.1,seconds)),observer)
        await ensure_document_access(page)
        # Apply filters only on a plausible inventory, not on arbitrary pages.
        plausible=e.listing or bool(e.links or e.detail_actions) or route_condition(page.url)!='UNKNOWN'
        if plausible and e.condition!='NEW_CONFIRMED' and (e.listing or e.condition=='USED_CONFIRMED'):
            if await apply_new_filter(page):
                observer.records.clear()
                e,snaps=await wait_evidence(page,min(limits.settle_seconds,seconds),observer)
        if not e.listing and (plausible or any(STOCK.search(words(h)) for s in snaps for h in s.get('headings',[]))):
            try:
                await page.evaluate('window.scrollBy(0, Math.min(window.innerHeight, 900))')
                e,snaps=await wait_evidence(page,min(1.2,seconds),observer)
            except Exception: pass
        return e,snaps


async def validate_inventory(page:Page,url:str):
    e,_=await inspect_page(page,url,DiscoveryLimits(),12)
    LOG.info('inventory validation requested=%s final=%s %s',url,page.url,e.reason)
    return e.listing,e.reason


async def menu_candidates(page,home):
    found=[]
    for frame in list(page.frames):
        try:
            controls=frame.locator('header button, nav button, [role=navigation] button, header a, nav a, [role=navigation] a, button[aria-label*="menu" i]')
            for i in range(min(await controls.count(),40)):
                el=controls.nth(i)
                if not await el.is_visible(): continue
                label=norm(await el.inner_text(timeout=500) or await el.get_attribute('aria-label') or '')
                if not re.search(r'\b(new|inventory|vehicles|shop|menu|browse|showroom)\b',label,re.I) or OFFTOPIC.search(label): continue
                try:
                    await el.hover(timeout=700)
                    if await el.evaluate("e=>e.tagName==='BUTTON'||e.getAttribute('role')==='button'||(e.tagName==='A'&&['','#'].includes(e.getAttribute('href')||''))") and (await el.get_attribute('aria-expanded')=='false' or re.search(r'\bmenu\b',label,re.I)):
                        await el.click(timeout=900)
                    await asyncio.sleep(.15)
                    found.extend(from_snapshots(home,await snapshots(page)))
                except Exception: continue
                if len(ranked(found))>=10: break
        except Exception: continue
    return ranked(found)


async def find_inventory(page:Page,limits=None):
    """Ordered discovery phases, with reserved crawl budget and UNKNOWN deferred."""
    limits=limits or DiscoveryLimits(); home=url_key(page.url)
    deadline=time.monotonic()+limits.total_seconds
    tried=set(); all_candidates=[]; unknown=[]; crawl_queue=[]; queued={}; serial=0
    sm=SitemapResult()
    def allowed(url):
        return not (same_site(home,url) and sm.robots and not sm.robots.can_fetch('*',url))
    def enqueue(url,score,depth):
        nonlocal serial
        if depth>limits.max_depth or not same_site(home,url) or url==home or not allowed(url) or url in tried or score<=-100: return
        old=queued.get(url)
        if old is not None and old<=depth: return
        queued[url]=depth; serial+=1
        heapq.heappush(crawl_queue,(-score,depth,serial,url))
    def expand(snaps,depth):
        for u,score in crawl_links(home,snaps): enqueue(u,score,depth)
    async def bounded(coro,end):
        remain=end-time.monotonic()
        if remain<=0:
            coro.close(); raise asyncio.TimeoutError
        return await asyncio.wait_for(coro,timeout=remain)
    async def inspect(c,end,depth=1):
        u=url_key(c.href)
        if u in tried or u==home or not allowed(c.href): return None
        if len(tried)>=limits.candidate_attempts+limits.crawl_pages: return None
        tried.add(u)
        LOG.info('inventory attempt phase=%s score=%.1f url=%s',c.source,c.score,u)
        try:
            e,snaps=await bounded(inspect_page(page,c.href,limits,max(.1,end-time.monotonic())),end)
            expand(snaps,depth+1)
            LOG.info('inventory result source=%s requested=%s final=%s accepted=%s %s',c.source,u,page.url,e.listing,e.reason)
            if not e.listing or url_key(page.url)==home: return None
            if not e.weak_listing and (e.condition=='NEW_CONFIRMED' or e.new_links or (route_condition(page.url)=='NEW' and e.condition!='USED_CONFIRMED')):
                _HANDOFF[page]=e
                return page.url,e.reason+('' if e.condition=='NEW_CONFIRMED' else '; verify new condition at VDP')
            # Don't throw away a valid listing just because its condition is not yet known.
            unknown.append((c.href,c.score,e))
        except AccessRestricted: raise
        except asyncio.TimeoutError: LOG.info('inventory candidate timed out: %s',u)
        except Exception as exc: LOG.info('inventory candidate failed %s: %s',u,exc)
        return None
    async def try_candidates(candidates,end,max_visits):
        before=len(tried)
        for c in ranked(candidates):
            if time.monotonic()>=end or len(tried)-before>=max_visits or len(tried)>=limits.candidate_attempts: break
            result=await inspect(c,end)
            if result: return result
        return None
    # Homepage is already rendered by CLI, so save its links before navigation.
    try: home_snaps=await bounded(snapshots(page),min(deadline,time.monotonic()+3))
    except asyncio.TimeoutError: home_snaps=[]
    # 1. robots.txt, sitemap indexes, XML and gzip. Bounded by time + request budget.
    try: sm=await bounded(sitemap_candidates(page,home,limits,deadline),min(deadline,time.monotonic()+limits.sitemap_seconds+.3))
    except asyncio.TimeoutError: LOG.info('sitemap phase time budget exhausted')
    _SITEMAP_VEHICLES[page]=sm.vehicle_pages
    LOG.info('cached %d sitemap vehicle identities for inventory-matched VDP selection',len(sm.vehicle_pages))
    direct=from_snapshots(home,home_snaps)
    all_candidates=ranked(sm.candidates+direct)
    expand(home_snaps,1)
    for u in sm.seeds: enqueue(u,crawl_score(u),1)
    # 2. Prefer discovered explicit new collections; homepage/structured corroboration boosts rank.
    strong=[c for c in all_candidates if route_condition(c.href)=='NEW' or (NEW.search(c.text) and not USED.search(c.text))]
    direct_end=min(deadline-18,time.monotonic()+22) if limits.total_seconds>=35 else deadline
    result=await try_candidates(strong,direct_end,8)
    if result: return *result,all_candidates
    # 3. Dynamic menus. Preserve a separate budget for deep links.
    if time.monotonic()<deadline:
        menu_end=min(deadline-12,time.monotonic()+9) if limits.total_seconds>=35 else deadline
        try:
            if url_key(page.url)!=home: await bounded(navigate_candidate(page,home,limits.navigation_seconds),menu_end)
            dynamic=await bounded(menu_candidates(page,home),menu_end)
            all_candidates=ranked(all_candidates+dynamic)
            expand(await bounded(snapshots(page),menu_end),1)
            result=await try_candidates(dynamic, min(deadline-8,time.monotonic()+8) if limits.total_seconds>=35 else deadline,4)
            if result: return *result,all_candidates
        except AccessRestricted: raise
        except Exception as exc: LOG.info('dynamic menu phase incomplete: %s',exc)
    # 4. General inventory can be filtered to New. Retain neutral candidates.
    if time.monotonic()<deadline:
        result=await try_candidates(all_candidates,min(deadline-8,time.monotonic()+8) if limits.total_seconds>=35 else deadline,4)
        if result: return *result,all_candidates
    # 5. Targeted recursive crawl. Unknown wording is NOT a rejection criterion.
    visits=0
    crawl_end=deadline-3 if limits.total_seconds>=20 else deadline
    while crawl_queue and visits<limits.crawl_pages and time.monotonic()<min(crawl_end,deadline-8 if unknown and limits.total_seconds>=20 else deadline):
        neg,depth,_,u=heapq.heappop(crawl_queue)
        if u in tried or queued.get(u)!=depth: continue
        c=InventoryCandidate(u,'',f'crawl-depth-{depth}',-neg)
        all_candidates=ranked(all_candidates+[c]); visits+=1
        result=await inspect(c,min(crawl_end,deadline-8 if unknown and limits.total_seconds>=20 else deadline,time.monotonic()+limits.navigation_seconds+limits.settle_seconds+1),depth)
        if result: return *result,all_candidates
    # 6. Return strongest usable UNKNOWN listing, so vehicle-level evidence can decide.
    for u,_,_ in sorted(unknown,key=lambda x:-x[1]):
        if time.monotonic()>=deadline: break
        try:
            e,_=await bounded(inspect_page(page,u,limits,max(.1,deadline-time.monotonic())),deadline)
            if e.listing:
                _HANDOFF[page]=e
                return page.url,e.reason+'; verify new condition at VDP',all_candidates
        except AccessRestricted: raise
        except Exception: pass
    LOG.info('inventory discovery exhausted attempted=%d crawl_visits=%d',len(tried),visits)
    return '', 'no validated inventory; see per-candidate logs', all_candidates
