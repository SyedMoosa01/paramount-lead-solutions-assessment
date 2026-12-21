"""Provider-neutral vehicle selection consuming discovery evidence, not guessed URLs.

Compatible with the existing CLI: open_vehicle returns (url, title, reason).
All successful detail navigation is kept in the supplied Page object.
"""
import asyncio
import logging
import re
import time
from dataclasses import dataclass, replace
from urllib.parse import urlsplit, unquote

from playwright.async_api import Page
from .browser import AccessRestricted,ensure_document_access,dismiss_overlay_once,frame_visible
from .inventory import (VIN, YEAR, PRICE, DETAIL, NEW, USED, STOCK, OFFTOPIC,
    PublicJSONObserver, evidence_snapshots, inspect_evidence, inventory_handoff,
    record_condition, route_condition, same_site, snapshots, structured_nodes, sitemap_vehicle_pages,
    vehicle_record, vehicle_url, web_url, url_key, words, norm)

LOG=logging.getLogger(__name__)
VIN_RE=VIN
YEAR_MODEL_RE=re.compile(r'(?:19|20)\d{2}[-_/][a-z]+',re.I)
DETAIL_RE=DETAIL

@dataclass
class VehicleCandidate:
    href: str
    text: str
    title: str
    rank: int
    index: int
    frame_url: str
    condition: str='UNKNOWN'


def vdp_link_rank(href:str,text:str='')->int:
    if not href or re.search(r'(?:compare|save|favorite|share|print|finance|payment|calendar|filter|facet)',urlsplit(href).path,re.I): return -20
    if VIN.search(href): return 5
    if vehicle_url(href): return 4
    if DETAIL.search(text): return 3
    return 0


def vdp_detail_signals(current_url:str,listing_url:str,text:str):
    """Legacy test helper: basic identity check, not the full live validator."""
    if url_key(current_url)==url_key(listing_url): return False,'URL unchanged'
    p=urlsplit(current_url)
    if not p.path.strip('/') and not p.fragment: return False,'homepage URL'
    has_vin=bool(VIN.search(current_url) or VIN.search(text))
    if not (has_vin or (vehicle_url(current_url) and PRICE.search(text) and YEAR.search(text))): return False,'not enough vehicle detail'
    return True,'vehicle detail page'


def _vin_values(node):
    return {str(v).upper() for k,v in node.items() if str(k).lower() in ('vin','vehicleidentificationnumber') and isinstance(v,str) and VIN.fullmatch(v)}


def flexible_detail_identity(url, snaps, listing_evidence):
    """Independent evidence: actual inventory link + individual page semantics.
    No fixed VIN, year, price, or structured-data requirement."""
    if not listing_evidence or url_key(url) not in {url_key(u) for u in listing_evidence.links}: return '', ''
    path=unquote(urlsplit(url).path).rstrip('/')
    slug=path.rsplit('/',1)[-1]
    if OFFTOPIC.search(words(path)): return '', ''
    generic=set('new used certified pre owned vehicle vehicles car cars inventory search results model models details detail sale for the a and in stock available shop view all'.split())
    route_words=set(words(slug).split())-generic
    route_words={w for w in route_words if len(w)>1 and not w.isdigit()}
    headings=[h for snap in snaps for h in snap.get('primaryHeadings',[]) if h]
    text=' '.join(snap.get('text','') for snap in snaps)
    visible_vins={m.group(0).upper() for m in VIN.finditer(text)}
    if len(visible_vins)==1 and PRICE.search(text):
        headings += [h for snap in snaps for h in ([snap.get('title','')]+snap.get('headings',[])) if h]
    # Explicit individual-detail signals, without needing any one particular spec.
    specs=bool(re.search(r'\b(?:technical (?:data|specifications)|vehicle (?:details|specifications)|exterior colou?r|interior colou?r|transmission|drivetrain|engine|mileage|stock (?:number|no)|vehicle identification number|equipment|powertrain)\b',text,re.I))
    inquiry=bool(re.search(r'\b(?:contact (?:dealer|seller|us)|request (?:information|a quote|price)|check availability|confirm availability|inquire|enquire|i.?m interested|get (?:your |today.?s )?price)\b',text,re.I))
    for h in headings:
        hw=set(words(h).split())-generic
        # A matching model heading on a distinct record route is strong evidence;
        # an inventory/listing title or repeated card count is not.
        if re.search(r'\b(?:inventory|search results|all vehicles|new vehicles|available vehicles|cars for sale)\b',words(h)): continue
        overlap=hw & route_words
        if overlap and (specs or inquiry) and (len(overlap)>=2 or re.search(r'(?:[-_/])(?:[A-Z0-9]{5,}|[A-Za-z]*\d[A-Za-z0-9]{3,})(?:\.[a-z]+)?$',path)):
            return h,'listing link + matching individual heading + '+('specification' if specs else 'inquiry')
    # Some individual record pages render the model as ordinary text rather
    # than a semantic heading. Accept this only when the actual selected URL
    # is a distinct record and the visible details corroborate its identity.
    labelled={m.upper() for m in re.findall(r'\bVIN\s*[:#]?\s*([A-HJ-NPR-Z0-9]{17})\b',text,re.I) if VIN.fullmatch(m)}
    if (len(labelled)==1 and len(visible_vins)==1 and PRICE.search(text) and specs and (inquiry or len(set(re.findall(r'\b(?:exterior colou?r|interior colou?r|transmission|drivetrain|engine|mileage|equipment|powertrain|technical (?:data|specifications))\b',text,re.I)))>=2)
            and re.search(r'(?:[-_/])[A-Z0-9]{5,}(?:\.[a-z]+)?$',path,re.I)):
        # A unique record token alone is not a model match: require at least
        # two meaningful route words in the visible detail content.
        model_words={w for w in route_words if not any(c.isdigit() for c in w) and len(w)>=3}
        matches=model_words & set(words(text).split())
        if len(matches)>=2:
            return next((s.get('title','') for s in snaps if s.get('title')), '') or slug.replace('-',' '),'listing record + unique labelled VIN + visible model and detail evidence'
    return '', ''


def detail_evidence(url,listing_url,snaps,listing_evidence=None):
    """Multiple independent identity and condition signals; related cards are not the VDP."""
    if url_key(url)==url_key(listing_url): return False,'URL unchanged','UNKNOWN',''
    p=urlsplit(url)
    if not p.path.strip('/') and not p.fragment: return False,'homepage URL','UNKNOWN',''
    title=''; headings=[]; texts=[]; details=[]; matching=[]; unmatched=[]
    target_vins={m.group(0).upper() for m in VIN.finditer(url)}
    for snap in snaps:
        headings.extend(snap.get('primaryHeadings',[]))
        texts.append(snap.get('text',''))
        details.extend(snap.get('details',[]))
        for node in structured_nodes(snap):
            if not vehicle_record(node): continue
            values=_vin_values(node)
            lower={str(k).lower():v for k,v in node.items()}
            href=next((lower[k] for k in ('vdpurl','detailurl','vehicleurl','url') if isinstance(lower.get(k),str)),None)
            node_url=web_url(snap.get('base') or url,href)
            if (target_vins & values) or (node_url and url_key(node_url)==url_key(url)):
                matching.append(node)
            elif values: unmatched.append(node)
    primary=next((h for h in headings if YEAR.search(h)), '')
    listing_heading=any(STOCK.search(words(h)) and not YEAR.search(h) for h in headings)
    main_text=' '.join(texts)
    explicit_vins={m.group(0).upper() for m in VIN.finditer(main_text)}
    if primary and not matching and not target_vins and len({v for node in unmatched for v in _vin_values(node)})==1:
        matching=unmatched
    identity=bool((primary and (target_vins or matching or explicit_vins or PRICE.search(main_text))) or matching or (target_vins and PRICE.search(main_text) and not listing_heading))
    flex_reason=''
    if not identity or (listing_heading and not primary and not matching):
        flexible,flex_reason=flexible_detail_identity(url,snaps,listing_evidence)
        if not flexible:
            return False,'not enough individual vehicle detail; primary_heading=%r; structured_match=%d; url_vin=%s; page_vin=%s; price=%s; listing_heading=%s' % (headings[:3],len(matching),bool(target_vins),bool(explicit_vins),bool(PRICE.search(main_text)),listing_heading),'UNKNOWN',''
        primary=flexible
    title=primary or next((str(node.get('name')) for node in matching if node.get('name')), '') or next((s.get('title','') for s in snaps if s.get('title')), '')
    positive=[]; negative=[]
    def add(c,source):
        if c=='NEW': positive.append(source)
        elif c=='USED': negative.append(source)
    for node in matching: add(record_condition(node),'matching structured vehicle')
    # New/Used in the *vehicle heading* is meaningful, not a footer/navigation label.
    if primary:
        if NEW.search(primary) and not USED.search(primary): add('NEW','vehicle heading')
        if USED.search(primary) and not NEW.search(primary): add('USED','vehicle heading')
    # Exact labelled condition fields, not arbitrary words in body copy.
    for d in details:
        if re.search(r'\b(?:newcondition|new)\b',d,re.I): add('NEW','labelled detail')
        if re.search(r'\b(?:usedcondition|used|pre[ -]?owned)\b',d,re.I): add('USED','labelled detail')
    for m in re.finditer(r'(?im)(?:^|\n)\s*(?:vehicle condition|condition|stock type)\s*:?\s*(new|used|pre[ -]?owned|certified pre[ -]?owned)\s*(?:\n|$)',main_text):
        add('NEW' if NEW.search(m.group(1)) else 'USED','labelled text')
    add(route_condition(url),'vehicle route')
    if listing_evidence:
        key=url_key(url)
        new_keys={url_key(u) for u in listing_evidence.new_links}
        used_keys={url_key(u) for u in listing_evidence.used_links}
        link_keys={url_key(u) for u in listing_evidence.links}
        if key in new_keys: add('NEW','selected listing record')
        if key in used_keys: add('USED','selected listing record')
        if key in link_keys and listing_evidence.new_collection and key not in used_keys: add('NEW','confirmed new collection')
    condition='NEW' if positive and not negative else 'USED' if negative and not positive else 'UNKNOWN'
    reason='vehicle identity verified; condition='+condition+'; new_signals='+','.join(positive)+'; used_signals='+','.join(negative)
    if flex_reason: reason+='; identity_evidence='+flex_reason
    return True,reason,condition,norm(title)


async def collect_vehicle_candidates(page:Page,listing_url:str)->list[VehicleCandidate]:
    ss=await snapshots(page); e=inspect_evidence(page.url,ss)
    handoff=inventory_handoff(page)
    candidates={}; index=0
    new_keys={url_key(u) for evidence in (e,handoff) if evidence for u in evidence.new_links}
    used_keys={url_key(u) for evidence in (e,handoff) if evidence for u in evidence.used_links}
    def add(href,text='',title='',base=listing_url,rank=0):
        nonlocal index
        u=web_url(base,href)
        if not u or url_key(u)==url_key(listing_url): return
        key=url_key(u)
        if key in used_keys or route_condition(u)=='USED': return
        r=max(rank,vdp_link_rank(u,text))
        if r<=0 or OFFTOPIC.search(words(urlsplit(u).path)): return
        condition='NEW' if key in new_keys else 'UNKNOWN'
        if condition=='NEW': r+=5
        elif route_condition(u)=='NEW': r+=2
        c=VehicleCandidate(u,text,title,r,index,base,condition); index+=1
        if key not in candidates or candidates[key].rank<c.rank: candidates[key]=c
    for s in ss:
        for a in s.get('links',[]):
            if a.get('chrome') or not a.get('visible',True): continue
            href=a.get('href',''); text=a.get('text',''); context=a.get('context','')
            u=web_url(s.get('base') or listing_url,href)
            if not u: continue
            context_ok=bool(VIN.search(context) or (YEAR.search(context) and PRICE.search(context)) or VIN.search(a.get('vin','')))
            if vehicle_url(u) or (context_ok and DETAIL.search(text)):
                add(u,text,context,s.get('base') or listing_url,3 if context_ok else 0)
    for evidence in (handoff,e):
        if evidence:
            for u in evidence.links: add(u,rank=4)
    result=sorted(candidates.values(),key=lambda c:(-c.rank,c.index))
    for c in result[:10]: LOG.info('vehicle candidate rank=%d condition=%s url=%s',c.rank,c.condition,c.href)
    return result


async def _wait_detail(page,listing_url,evidence,observer,seconds=5.0):
    end=time.monotonic()+seconds
    while True:
        ss=await evidence_snapshots(page,observer)
        valid,reason,condition,title=detail_evidence(page.url,listing_url,ss,evidence)
        if valid and condition!='UNKNOWN': return valid,reason,condition,title
        if time.monotonic()>=end: return valid,reason,condition,title
        await asyncio.sleep(.3)


async def validate_vdp(page:Page,listing_url:str):
    ok,reason,condition,_=detail_evidence(page.url,listing_url,await snapshots(page),inventory_handoff(page))
    return ok and condition=='NEW',reason


async def open_vehicle(page:Page,listing_url:str,exclude_urls=()):
    """Only browse; no lead submission. Validate condition at the individual VDP."""
    inherited=inventory_handoff(page)
    deadline=time.monotonic()+32
    excluded={url_key(u) for u in exclude_urls}; tried=set(excluded); last_reason='no_vehicle_found'
    candidates=await collect_vehicle_candidates(page,listing_url)
    if not candidates:
        for _ in range(2):
            await page.evaluate('window.scrollBy(0,window.innerHeight)')
            await asyncio.sleep(.4)
            candidates=await collect_vehicle_candidates(page,listing_url)
            if candidates: break
    if not candidates or (inherited and inherited.detail_actions and len(candidates)<3):
        # Click-only listings can expose a real VIN while the visible action
        # opens an SPA panel with no usable URL. Join the listing's actual
        # record identity to already discovered public vehicle sitemap URLs.
        # Do not synthesize a route or choose an unrelated sitemap vehicle.
        live=inspect_evidence(page.url,await snapshots(page))
        vins=set(live.card_vins)|set(inherited.card_vins if inherited else ())
        index=sitemap_vehicle_pages(page)
        joined=[]
        for vin in sorted(vins):
            for href in index.get(vin,[]):
                if route_condition(href)=='USED' or url_key(href) in excluded: continue
                joined.append(VehicleCandidate(href,'',vin,8,len(joined),listing_url,'UNKNOWN'))
        if joined:
            LOG.info('vehicle fallback: %d public detail URLs matched exactly to visible inventory VINs',len(joined))
            keys={url_key(c.href) for c in candidates}
            candidates.extend(c for c in joined if url_key(c.href) not in keys)
            if inherited:
                inherited=replace(inherited,links=tuple(set(inherited.links)|{c.href for c in joined}))
    for c in candidates[:8]:
        if time.monotonic()>=deadline: break
        key=url_key(c.href)
        if key in tried: continue
        tried.add(key)
        try:
            async with PublicJSONObserver(page) as observer:
                response=await page.goto(c.href,wait_until='domcontentloaded',timeout=max(1,int(min(7,deadline-time.monotonic())*1000)))
                await ensure_document_access(page,response)
                if response and response.status>=400:
                    LOG.info('vehicle response HTTP %d %s',response.status,c.href); continue
                valid,reason,condition,title=await _wait_detail(page,listing_url,inherited,observer,min(5.0,max(.1,deadline-time.monotonic())))
                await ensure_document_access(page)
                LOG.info('vehicle validation %s valid=%s %s',page.url,valid,reason)
                if valid and condition=='NEW' and url_key(page.url) not in excluded: return page.url,title or c.text or c.title,reason
                last_reason=reason
        except AccessRestricted: raise
        except Exception as exc: LOG.info('vehicle candidate failed %s: %s',c.href,exc)
    # Click-only cards: derive the selected record from the real visible card.
    # Do not guess routes or treat inquiry buttons as VDP navigation.
    if time.monotonic()<deadline:
        try:
            if url_key(page.url)!=url_key(listing_url):
                response=await page.goto(listing_url,wait_until='domcontentloaded',timeout=5000)
                await ensure_document_access(page,response)
            await dismiss_overlay_once(page)
            attempted_cards=set()
            while time.monotonic()<deadline and len(attempted_cards)<6:
                picked=False
                for frame in list(page.frames):
                    if not await frame_visible(frame): continue
                    buttons=frame.get_by_role('button',name=DETAIL).or_(frame.get_by_role('link',name=DETAIL))
                    for i in range(min(await buttons.count(),30)):
                        if time.monotonic()>=deadline: break
                        button=buttons.nth(i)
                        if not await button.is_visible(): continue
                        card=await button.evaluate(r"""e=>{for(let p=e.parentElement,n=0;p&&n<12;p=p.parentElement||p.getRootNode()?.host,n++){if(p.matches('body,html,main,header,nav,footer'))break;let t=(p.innerText||'').trim(),vin=p.getAttribute('data-vin')||'',c=p.getAttribute('data-condition')||p.getAttribute('data-vehicle-condition')||'';if(t.length>1800)break;if(vin||(/\b(?:19|20)\d{2}\b/.test(t)&&/\$\s*[\d,]+|\bMSRP\b/i.test(t)))return {text:t,vin,condition:c};}return {text:'',vin:'',condition:''}}""")
                        text=card['vin']+' '+card['text']
                        if not (VIN.search(text) or (YEAR.search(text) and PRICE.search(text))): continue
                        if route_condition(listing_url)=='USED' or USED.search(card['condition']): continue
                        fingerprint=(frame.url, card['vin'],card['text'])
                        if fingerprint in attempted_cards: continue
                        attempted_cards.add(fingerprint);picked=True
                        LOG.info('vehicle card action selected via actual listing control')
                        before=set(page.context.pages)
                        try:
                            await button.click(trial=True,timeout=1500)
                        except Exception:
                            if not await dismiss_overlay_once(page): continue
                            await button.click(trial=True,timeout=1500)
                        async with PublicJSONObserver(page) as observer:
                            try: await button.click(timeout=2500)
                            except Exception as exc: LOG.info('detail click completed ambiguously: %s',type(exc).__name__)
                            # Wait for a distinct route or popup; slow SPA changes
                            # are normal. Keep the selected card, not a guessed VIN.
                            until=min(deadline,time.monotonic()+5)
                            while time.monotonic()<until:
                                for popup in set(page.context.pages)-before:
                                    try:
                                        await popup.wait_for_load_state('domcontentloaded',timeout=1800)
                                        await ensure_document_access(popup)
                                        if web_url(page.url,popup.url) and popup.url.startswith(('http://','https://')):
                                            response=await page.goto(popup.url,wait_until='domcontentloaded',timeout=3000)
                                            await ensure_document_access(page,response)
                                    finally: await popup.close()
                                await ensure_document_access(page)
                                if url_key(page.url)==url_key(listing_url):
                                    record_vins={m.group(0).upper() for m in VIN.finditer(text)}
                                    if record_vins:
                                        for frame in page.frames:
                                            if frame is page.main_frame or not await frame_visible(frame): continue
                                            frame_vins={m.group(0).upper() for m in VIN.finditer(frame.url)}
                                            if frame_vins & record_vins and vehicle_url(frame.url) and frame.url.startswith(('https://','http://')):
                                                # Use the actual loaded frame route, never a guessed one.
                                                response=await page.goto(frame.url,wait_until='domcontentloaded',timeout=2500)
                                                await ensure_document_access(page,response)
                                                break
                                if url_key(page.url)!=url_key(listing_url):
                                    # Require actual destination identity, not merely
                                    # a click or a new URL. Carry collection condition
                                    # only if the selected card is not marked used.
                                    ss=await evidence_snapshots(page,observer)
                                    record_vins={m.group(0).upper() for m in VIN.finditer(text)}
                                    actual_vins={m.group(0).upper() for m in VIN.finditer(page.url+' '+' '.join(x.get('text','') for x in ss))}
                                    ev=inherited
                                    if ev and record_vins and record_vins & actual_vins and not USED.search(card['condition']):
                                        ev=replace(ev,links=tuple(set(ev.links)|{page.url}),new_links=tuple(set(ev.new_links)|({page.url} if NEW.search(card['condition']) else set())))
                                    valid,reason,condition,title=detail_evidence(page.url,listing_url,ss,ev)
                                    LOG.info('clicked vehicle validation %s valid=%s %s',page.url,valid,reason)
                                    if valid and condition=='NEW' and url_key(page.url) not in excluded: return page.url,title,reason
                                    last_reason=reason
                                await asyncio.sleep(.3)
                        if time.monotonic()<deadline:
                            response=await page.goto(listing_url,wait_until='domcontentloaded',timeout=4000)
                            await ensure_document_access(page,response)
                        break
                    if picked: break
                if not picked: break
        except AccessRestricted: raise
        except Exception as exc: LOG.info('click-only vehicle fallback failed: %s',exc)
    return '', '', 'no_vehicle_found; '+last_reason
