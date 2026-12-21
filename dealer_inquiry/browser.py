"""Shared browser helpers. Never dismiss a dialog merely because it is a dialog."""
import asyncio
import logging
import re
import time
import uuid
from pathlib import Path
from collections import Counter
from typing import Any
from urllib.parse import unquote
from playwright.async_api import async_playwright, BrowserContext, Page, Response
from .util import absolute_url, normalize_url

LOG=logging.getLogger(__name__)

class AccessRestricted(Exception):
    def __init__(self,reason,status='blocked_bot'):
        super().__init__(reason); self.status=status

async def ensure_document_access(page,response=None):
    if response is not None and getattr(response,'status',0) in (401,403,429):
        raise AccessRestricted(f'HTTP {response.status} document access restricted; stopped')
    from .submit import captcha_visible,blocked_page
    if await captcha_visible(page): raise AccessRestricted('interactive challenge; stopped','blocked_captcha')
    if await blocked_page(page): raise AccessRestricted('access restricted; stopped')

def install_logging():
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')

class NetworkCapture:
    def __init__(self,limit=1000):
        self.limit=limit; self.requests=[]; self._index={}
        self.failures=Counter(); self.http_errors=Counter(); self.pending=set(); self.guard_blocks=0
        self.contact_observed=False
    def attach(self,context):
        # These properties are synchronous. Recording immediately also removes a race
        # between scheduled request and response callbacks.
        context.on('request',self._record_request)
        context.on('response',self._record_response)
        context.on('requestfinished',self._finished)
        context.on('requestfailed',self._failed)
    def _record_request(self,request):
        if getattr(request,'resource_type','') in ('fetch','xhr','document'): self.pending.add(request)
        if request.method not in ('POST','PUT','PATCH'): return
        try: data=unquote(request.post_data or '')
        except Exception: data=''
        item={'url':request.url,'method':request.method,'post_data':data,'status':None}
        self.requests.append(item); self._index[request]=item
        if len(self.requests)>self.limit:
            old=self.requests.pop(0)
            for key,value in list(self._index.items()):
                if value is old: self._index.pop(key,None); break
    def _record_response(self,response):
        if getattr(response.request,'resource_type','') in ('fetch','xhr','document') and response.status>=400:
            self.http_errors[str(response.status)]+=1
        item=self._index.pop(response.request,None)
        if item is not None: item['status']=response.status
    def _finished(self,request): self.pending.discard(request)
    def _failed(self,request):
        self.pending.discard(request)
        if getattr(request,'resource_type','') in ('fetch','xhr','document'):
            self.failures[request.resource_type]+=1
    def diagnostic_summary(self):
        return {'pending_fetch_xhr_document':len(self.pending),'http_errors':dict(self.http_errors),
                'request_failures':dict(self.failures),'dry_run_contact_blocks':self.guard_blocks}
    async def _on_request(self,request): self._record_request(request)
    async def _on_response(self,response): self._record_response(response)

async def close_context(context):
    try: await context.close()
    except Exception: pass

async def navigate(page,url,timeout_ms=30000):
    response=await page.goto(normalize_url(url),wait_until='domcontentloaded',timeout=timeout_ms)
    await ensure_document_access(page,response)
    try: await page.wait_for_load_state('load',timeout=8000)
    except Exception: pass

async def safe_screenshot(page,path):
    try:
        path.parent.mkdir(parents=True,exist_ok=True)
        await page.screenshot(path=str(path),full_page=True,timeout=5000)
    except Exception: LOG.warning('Could not capture screenshot %s',path)

async def pages_from_click(page,locator,timeout_ms=3000):
    old_url=page.url; old_pages=set(page.context.pages)
    try: await locator.click(timeout=5000)
    except Exception as exc: LOG.info('click did not complete: %s',type(exc).__name__)
    # Never click again merely because a navigation or popup did not occur.
    deadline=asyncio.get_running_loop().time()+timeout_ms/1000
    while asyncio.get_running_loop().time()<deadline:
        for candidate in page.context.pages:
            if candidate not in old_pages and not candidate.is_closed():
                return candidate,True
        if not page.is_closed() and page.url!=old_url: return page,True
        await asyncio.sleep(.15)
    return page,False

# Cookie banners: prefer acceptance, then rejection or dismissal. Never remove DOM.
COOKIE_CONTROL=("#onetrust-reject-all-handler, #CybotCookiebotDialogBodyButtonDecline, "
                "[id*=cookie i] button:text-is('Reject all'), [class*=cookie i] button:text-is('Reject all'), "
                "[id*=consent i] button:text-is('Reject all'), [class*=consent i] button:text-is('Reject all')")
COOKIE_ROOT='[id*=cookie i],[class*=cookie-banner i],[id*=consent i],[class*=consent-banner i],[data-termly-part="consent-banner"]'
CHAT_ROOT='[id*=chatbot i],[class*=chatbot i],[id*=chat-widget i],[class*=chat-widget i],[role=dialog][aria-label*=chat i]'
NEGATIVE=re.compile(r'^(?:reject(?: all| non[- ]essential cookies)?|decline(?: all)?|deny(?: all| targeting cookies)?|(?:strictly )?necessary(?: cookies)? only|(?:allow|accept) (?:only )?(?:necessary|essential)(?: cookies)?(?: only)?|only (?:necessary|essential)(?: cookies)?|no thanks|do not accept)(?:[.!])?$',re.I)
CLOSE=re.compile(r'^(?:close|dismiss|minimi[sz]e|hide)(?: (?:the )?(?:chat|chatbot|chat window|notification|popup|pop-up|banner|dialog|cookie banner))?$|^[×✕✖]$',re.I)


# Common composed-tree helpers for scripts passed to Playwright evaluate().
# Playwright selectors already cross open shadow roots; native querySelector does not.
DOM_JS = r"""
const diUp=e=>e?.assignedSlot||e?.parentElement||e?.getRootNode()?.host||null;
const diClosest=(e,sel)=>{for(let p=e;p;p=diUp(p)){if(p.matches?.(sel))return p;}return null;};
const diAll=(root,sel)=>{const out=new Set(),seen=new Set();function walk(r){if(!r||seen.has(r))return;seen.add(r);for(const e of r.querySelectorAll(sel))out.add(e);for(const e of r.querySelectorAll('*')){if(e.shadowRoot)walk(e.shadowRoot);if(e.tagName==='SLOT')for(const a of e.assignedElements({flatten:true})){if(a.matches(sel))out.add(a);walk(a);if(a.shadowRoot)walk(a.shadowRoot);}}if(r.shadowRoot)walk(r.shadowRoot);}walk(root);return [...out];};
const diOne=(root,sel)=>diAll(root,sel)[0]||null;
const diBlocked=e=>{for(let p=e;p;p=diUp(p)){if(p.matches?.('[hidden],[inert],[aria-hidden=true]'))return true;const s=getComputedStyle(p);if(s.display==='none'||s.visibility==='hidden'||s.visibility==='collapse'||s.contentVisibility==='hidden'||(p!==e&&s.opacity==='0'))return true;}return false;};
const diVisible=e=>{if(!e||!e.isConnected||diBlocked(e))return false;const r=e.getBoundingClientRect(),s=getComputedStyle(e);return r.width>1&&r.height>1&&s.opacity!=='0';};
// Layout visibility follows the browser's geometry/CSS, without treating
// accessibility attributes or opacity animations as proof of display:none.
// Actual UI activation still requires Playwright's actionability trial.
const diLayoutVisible=e=>{if(!e||!e.isConnected)return false;const s=getComputedStyle(e),r=e.getBoundingClientRect();return r.width>0&&r.height>0&&s.visibility!=='hidden'&&s.visibility!=='collapse';};
// Record actual DOM identity between scans, without sending data or keeping
// client/customer values. A new document gets a new namespace.
const diState=document.__diDiscoveryState||(document.__diDiscoveryState={ids:new WeakMap(),next:0,doc:Math.random().toString(36).slice(2)});
const diDocumentId=diState.doc;
const diStableId=e=>{if(!diState.ids.has(e))diState.ids.set(e,++diState.next);return diState.ids.get(e);};
const diLabel=e=>(e?.innerText||e?.textContent||'').trim();
const diWidgetMeta=e=>[e.id,e.getAttribute('class'),e.getAttribute('role'),e.getAttribute('aria-label'),e.getAttribute('title'),e.getAttribute('data-termly-part')].filter(Boolean).join(' ');
const diPrivacy=/cookie|consent[-_ ]?(?:root|banner|dialog|modal|manager|preferences|settings)|privacy[-_ ]?(?:banner|manager|modal|dialog|preferences|notice|notification|settings|choices)|tracking preferences|onetrust|cookiebot|termly|ensnotifybanner|ensprivacymanager/i;
const diChat=/chat[-_ ]*(?:bot|widget|window|popup|notification|teaser|bubble|prompt|launcher|bodyview|container|panel|header)|live chat|chat with us|messenger|conversation widget|message widget|live support/i;
const diNewsletter=/\b(?:newsletter|subscribe|sign up for (?:our |the )?(?:news|offers|updates)|join (?:our |the )?mailing list|stay (?:informed|updated|in the loop)|get (?:the )?latest updates)\b/i;
const diPromotion=/\b(?:special promotion|voucher|coupon|redemption|sweepstakes|claim (?:your|a) (?:reward|offer))\b/i;
const diInquiry=/\b(?:vehicle inquiry|check (?:vehicle )?availability|confirm availability|request (?:more )?info(?:rmation)?|ask (?:us )?a question|request (?:a )?quote|contact (?:us|dealer|sales)|vehicle interest|inquire|i.?m interested)\b/i;
const diWidgetShell='dialog,[role=dialog],[aria-modal=true],[class*=modal i],[class*=popup i],[class*=overlay i],[class*=banner i],[id*=banner i]';
const diLocalWidget=e=>{
 let fallback=null;
 for(let p=diUp(e),n=0;p&&n<12&&!p.matches('body,html,main,header,footer,nav');p=diUp(p),n++){
   if(!p.matches(diWidgetShell)&&!diPrivacy.test(diWidgetMeta(p))&&!diChat.test(diWidgetMeta(p)))continue;
   if(!fallback)fallback=p;
   const purpose=diWidgetPurpose(p);
   if(purpose.lead||purpose.cookie||purpose.chat||purpose.promo||p.matches('dialog,[role=dialog],[aria-modal=true]'))return p;
 }
 return fallback;
};
const diWidgetPurpose=root=>{
 if(!root)return {cookie:false,chat:false,promo:false,lead:false,contact:false};
 const titles=[root.getAttribute('aria-label')||'',root.getAttribute('title')||'',...diAll(root,'h1,h2,h3,h4,legend,[role=heading]').filter(diVisible).map(diLabel)];
 const actions=diAll(root,'button,input[type=submit],[role=button]').filter(diVisible).map(e=>[diLabel(e),e.value,e.getAttribute('aria-label')].filter(Boolean).join(' '));
 const purpose=titles.concat(actions).join(' ');
 const meta=diWidgetMeta(root);
 const lead=root.matches('[data-di-lead-scope]')||!!diOne(root,'[data-di-lead-scope]');
 const contact=diAll(root,'input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=button]):not([type=submit]),textarea').filter(diLayoutVisible).some(e=>/email|e-mail|phone|mobile|telephone|\btel\b|name|message/i.test([e.type,e.id,e.name,e.getAttribute('autocomplete'),e.getAttribute('placeholder'),e.getAttribute('aria-label')].join(' ')));
 const inquiry=diInquiry.test(purpose);
 const privacy=diPrivacy.test(meta+' '+titles.join(' '));
 return {cookie:privacy&&!lead&&!contact,
         chat:diChat.test(meta+' '+titles.join(' '))&&!inquiry,
         promo:(diNewsletter.test(purpose)||diPromotion.test(purpose))&&!inquiry,
         lead,contact};
};
const diTextCache=new WeakMap();
const diText=e=>{if(!e)return '';if(diTextCache.has(e))return diTextCache.get(e);let t=diLabel(e);for(const n of [e,...diAll(e,'*')])if(n.shadowRoot&&diVisible(n))for(const child of n.shadowRoot.children)if(diVisible(child))t+='\n'+diLabel(child);t=t.trim();diTextCache.set(e,t);return t;};
"""

def with_dom(script):
    """Wrap an existing JS arrow function in a local, shared helper scope."""
    return '(...args)=>{'+DOM_JS+'return ('+script+')(...args);}'

# Scroll only through visible ordinary page/scroll-panel surfaces. No clicks,
# hidden-element changes, challenge handling, or requests to internal endpoints.
SCROLL_JS = with_dom(r"""() => {
 const root=document.scrollingElement;
 const advance=e=>{const before=e.scrollTop;const step=Math.max(150,Math.floor(e.clientHeight*.75));e.scrollBy({top:step,behavior:'instant'});return Math.abs(e.scrollTop-before)>2;};
 const panels=diAll(document,'main,section,article,div,aside,[role=dialog],[role=region]').filter(e=>{const s=getComputedStyle(e),r=e.getBoundingClientRect();return diVisible(e)&&r.bottom>0&&r.top<innerHeight&&r.right>0&&r.left<innerWidth&&r.width>120&&r.height>100&&/auto|scroll/.test(s.overflowY)&&e.scrollHeight>e.clientHeight+30&&!diClosest(e,'header,nav,footer');});
 for(const e of panels.filter(e=>diClosest(e,'dialog,[role=dialog],[aria-modal=true]')).slice(0,8))if(advance(e))return true;
 if(root&&root.scrollHeight>root.clientHeight+10&&advance(root))return true;
 for(const e of panels.slice(0,16))if(advance(e))return true;
 return false;
}""")

async def advance_lazy_content(page):
    from .submit import captcha_visible, blocked_page
    if await captcha_visible(page) or await blocked_page(page): return False
    # Main frame first; then visible embedded widgets, never hidden frames.
    for frame in list(page.frames):
        try:
            if not await frame_visible(frame): continue
            if await frame.evaluate(SCROLL_JS):
                LOG.info('lazy content: advanced visible scroll surface frame=%s',frame.url)
                return True
        except Exception: continue
    return False

# Candidate-first scan: a visible cookie control may occur deep inside
# a large consent container or after dozens of unrelated buttons. Scan the
# control itself, then verify its surrounding UI. No site-specific selector.
OVERLAY_JS=with_dom(r'''els=>els.flatMap((e,i)=>{
 const r=e.getBoundingClientRect(),s=getComputedStyle(e);
 if(!diVisible(e)||e.disabled||e.getAttribute('aria-disabled')==='true')return [];
 const root=e.getRootNode(), ids=(e.getAttribute('aria-labelledby')||'').split(/\s+/).filter(Boolean);
 const refs=ids.map(id=>(root.getElementById?.(id)||document.getElementById(id))?.textContent||'');
 const labels=[e.getAttribute('aria-label'),e.getAttribute('title'),e.innerText,e.value,e.getAttribute('alt'),...refs].filter(x=>x&&x.trim());
 const hint=[e.id,typeof e.className==='string'?e.className:'',e.getAttribute('data-dismiss'),e.getAttribute('data-bs-dismiss'),e.getAttribute('data-action'),e.getAttribute('data-testid'),e.getAttribute('data-termly-part')].filter(Boolean).join(' ');
 if(!labels.length&&!hint)return [];
 // Only potential dismissals need an expensive ancestor/context scan.
 if(!/accept|allow|agree|reject|decline|deny|refuse|disable|necessary|essential|no thanks|not now|maybe later|skip for now|do not (?:accept|allow)|without accepting|close|dismiss|minimi[sz]e|hide|end chat|settings|preferences|customi[sz]e|privacy choices|[×✕✖✗]|^x$/i.test(labels.join(' ')+' '+hint))return [];
 if(e.form&&['submit','image','reset'].includes(e.type))return [];
 if(e.tagName==='A'&&!/^(?:#.*|javascript:\s*void\s*\(\s*0\s*\)\s*;?)?$/i.test(e.getAttribute('href')||''))return [];
 if(diOne(e,'input,textarea,select,button,a,[role=button]'))return [];
 if(!e.matches('button,[role=button],input[type=button],a,[data-dismiss],[data-bs-dismiss],[tabindex],[onclick]')&&s.cursor!=='pointer')return [];
 // Modal footers/close icons can be siblings of the inquiry form rather
 // than descendants of its selected scope. Protect the complete local dialog.
 const shell=diLocalWidget(e);
 const local=diWidgetPurpose(shell);
 const selectedLead=local.lead||!!diClosest(e,'[data-di-lead-scope]');
 const inquiryShell=selectedLead||(local.contact&&!local.promo&&!local.cookie&&!local.chat)||!!(shell&&diAll(shell,'iframe').some(diLayoutVisible)&&!local.promo&&!local.cookie&&!local.chat);
 let meta=[],text=[],inForm=!!diClosest(e,'[data-di-lead-scope]')||inquiryShell;
 const owner=e.form||diClosest(e,'form');
 if(owner&&diOne(owner,'input[type=email],input[type=tel],textarea,input[type=password],input[autocomplete=given-name],input[autocomplete=family-name]'))inForm=true;
 for(let p=e,n=0;p&&n<12;p=diUp(p),n++){
   if(p.matches('body,html,main'))break;
   meta.push([p.id,p.className,p.getAttribute('role'),p.getAttribute('aria-label'),p.getAttribute('data-termly-part')].join(' '));
   const raw=diLabel(p);if(raw.length<2000){const t=diText(p);if(t&&t.length<2000)text.push(t);}
   // A close control can be a sibling of the actual promotional iframe.
   // Include only URLs inside a bounded dialog/widget, not every iframe on the VDP.
   if(p.matches('dialog,[role=dialog],[aria-modal=true],[class*=modal i],[class*=popup i],[class*=overlay i]')){
     const frames=[...diAll(p,'iframe[src]')];if(frames.length<=3)meta.push(...frames.map(f=>f.getAttribute('src')||''));
   }
 }
 return [{index:i,key:diDocumentId+':'+diStableId(e),labels,hint,meta:meta.join(' '),text:text.join(' ').slice(0,3500),inForm,inquiryShell,selectedLead,cookieWidget:local.cookie,chatWidget:local.chat,promoWidget:local.promo}];
})''')

COOKIE_ACCEPT=re.compile(r'^(?:(?:accept|allow|agree to|enable)(?: all)? cookies(?: and continue)?|(?:accept|allow)(?: all(?: and continue)?)?|agree to all|i accept)[.!]?$',re.I)
STRONG_COOKIE_ACCEPT=re.compile(r'^(?:accept|allow|agree to|enable)(?: all)? cookies(?: and continue)?[.!]?$',re.I)
STRONG_COOKIE=re.compile(r'^(?:deny|reject|decline|refuse|disable) (?:all |optional |non[- ]essential |non[- ]necessary |targeting |advertising |analytics |marketing |unnecessary )?cookies[.!]?$|^(?:accept|allow|use) (?:only )?(?:essential|necessary|strictly necessary) cookies(?: only)?[.!]?$',re.I)
COOKIE_CONTEXT=re.compile(r'cookie|consent[-_ ]?(?:root|banner|dialog|modal|manager|preferences|settings)|privacy[-_ ]?(?:banner|manager|modal|dialog|preferences|notice|notification|settings|choices)|tracking preferences|onetrust|cookiebot|termly|ensnotifybanner|ensprivacymanager',re.I)
CHAT_CONTEXT=re.compile(r'chat[-_ ]*(?:bot|widget|window|popup|notification|teaser|bubble|prompt|launcher|bodyview|container|panel|header)|live chat|chat with us|messenger|conversation widget|message widget|live support',re.I)
PROMO_CONTEXT=re.compile(r'newsletter|subscribe|sign up for (?:offers|updates)|special promotion|\bvoucher\b|\bcoupon\b|\bredemption\b|\bsweepstakes\b|claim (?:your|a) (?:reward|offer)',re.I)
CLOSE_ACTION=re.compile(r'^(?:close|dismiss|minimi[sz]e|hide)(?: (?:the )?(?:chat(?:bot| window| notification| popup| bubble| prompt)?|notification|popup|pop-up|banner|dialog|cookie banner|privacy banner|cookie settings|cookie preferences|privacy settings|privacy preferences|preferences|offer|window|modal))?[.!]?$|^(?:end chat|[×✕✖✗x])[.!]?$',re.I)
DECLINE_WIDGET=re.compile(r'^(?:no thanks|not now|maybe later|skip for now|dismiss offer)[.!]?$',re.I)
COOKIE_NEGATIVE=re.compile(r'^(?:reject|decline|deny|refuse|disable)(?: (?:all(?: (?:optional|non[- ]essential|non[- ]necessary|unnecessary))?|optional|non[- ]essential|non[- ]necessary|unnecessary|marketing|targeting|advertising|analytics))?(?: cookies| tracking)?[.!]?$|^(?:(?:use|allow|accept) (?:only )?|only )?(?:strictly )?(?:essential|necessary)(?: cookies)?(?: only)?[.!]?$|^(?:continue without accepting(?: cookies)?|continue with (?:only )?(?:essential|necessary) cookies|reject all|decline optional cookies|do not (?:accept|allow)(?: cookies)?|no thanks)[.!]?$',re.I)
COOKIE_SETTINGS=re.compile(r'^(?:manage (?:my |your )?(?:cookies|cookie (?:settings|preferences|choices)|consent(?: settings| preferences)?|preferences|privacy(?: choices| settings| preferences)?|settings)|(?:cookie|privacy|consent|tracking) (?:settings|preferences|choices)|customi[sz]e(?: (?:cookies|preferences|settings))?|change cookie preferences)[.!]?$' ,re.I)


def overlay_action(row, protect_inquiry=False):
    labels=[x.strip() for x in row.get('labels',[]) if x.strip()]
    context=row.get('meta','')+' '+row.get('text','')
    if re.search(r'captcha|verify (?:you are|human)|security challenge|access denied|request blocked',context,re.I): return ''
    if row.get('selectedLead'): return ''
    cookie=row.get('cookieWidget',False)
    # Generic acceptance is allowed only within a recognized cookie widget.
    if not row.get('inquiryShell') and any((cookie and COOKIE_ACCEPT.fullmatch(x)) or STRONG_COOKIE_ACCEPT.fullmatch(x) for x in labels):
        return 'cookie acceptance'
    if any(re.search(r'\b(?:submit|send|purchase|apply|accept all|allow all|agree|sign up|subscribe)\b',x,re.I) for x in labels): return ''
    chat=row.get('chatWidget',False)
    promo=row.get('promoWidget',False)
    # Explicit cookie rejection can be recognized even with opaque widget IDs.
    # Generic Reject/Decline needs independent privacy context.
    if any(STRONG_COOKIE.fullmatch(x) for x in labels) and not row.get('inquiryShell'):
        return 'cookie rejection'
    if cookie and any(COOKIE_NEGATIVE.fullmatch(x) or NEGATIVE.fullmatch(x) for x in labels):
        return 'cookie rejection'
    if row.get('inquiryShell'): return ''
    # A newsletter's own heading or subscribe button overrides the inferred
    # contact-field heuristic, never the selected lead protection above.
    dismiss=any(CLOSE_ACTION.fullmatch(x) for x in labels)
    hint=re.sub(r'([a-z0-9])([A-Z])',r'\1 \2',row.get('hint','')).replace('_',' ').replace('-',' ')
    dismiss=dismiss or (not labels and bool(re.search(r'\b(?:close|dismiss|minimize|minimise)\b',hint,re.I)))
    if cookie:
        if dismiss: return 'cookie dismissal'
        if any(COOKIE_SETTINGS.fullmatch(x) for x in labels): return 'cookie settings'
    if promo and (dismiss or any(DECLINE_WIDGET.fullmatch(x) for x in labels)):
        return 'promotion dismissal'
    if chat and (dismiss or any(DECLINE_WIDGET.fullmatch(x) for x in labels)):
        return 'chat dismissal'
    # Unknown contact forms/popups remain open for form.py, including after a CTA.
    return ''


async def frame_visible(frame):
    """Visibility in an iframe is not proof its embedding frame is visible."""
    try:
        while frame.parent_frame:
            owner=await frame.frame_element()
            if not await owner.is_visible(): return False
            if await owner.evaluate("e=>{for(let p=e;p;p=p.parentElement||p.getRootNode()?.host){const s=getComputedStyle(p);if(p.matches('[inert]')||s.display==='none')return true}return false}"): return False
            frame=frame.parent_frame
        return True
    except Exception: return False

_COOKIE_PREFERENCES_JS = with_dom(r"""() => {
 const sel='input[type=checkbox],[role=switch],[role=checkbox]';
 const ctl='button,input[type=button],input[type=submit],[role=button],a';
 const label=e=>[e.getAttribute('aria-label'),e.getAttribute('title'),e.value&&e.tagName==='INPUT'&&e.type!=='checkbox'?e.value:'',diLabel(e)].filter(Boolean).join(' ').trim();
 const accept=/^(?:(?:accept|allow|agree to|enable)(?: all)? cookies(?: and continue)?|(?:accept|allow)(?: all(?: and continue)?)?|agree to all|i accept)[.!]?$/i;
 const reject=/^(?:reject|decline|deny|refuse|disable) (?:all(?: (?:optional|non[- ]essential|non[- ]necessary))?|optional|non[- ]essential|non[- ]necessary)(?: cookies| tracking)?[.!]?$/i;
 const save=/^(?:save|save (?:my |your |the )?(?:cookie |privacy |consent )?(?:settings|preferences|choices|selection)|confirm (?:my |your |the )?(?:cookie |privacy |consent )?(?:settings|preferences|choices|selection)|apply (?:cookie |privacy )?(?:settings|preferences|choices)|allow (?:selected|necessary|essential) cookies)[.!]?$/i;
 const roots=diAll(document,'dialog[open],[role=dialog],[aria-modal=true],[id*=privacy i],[class*=privacy-manager i],[class*=consent-manager i],[id*=cookie-settings i],[class*=cookie-settings i],[id*=cookie-preferences i],[class*=cookie-preferences i]').filter(r=>diVisible(r)&&diWidgetPurpose(r).cookie&&!diWidgetPurpose(r).lead&&!diWidgetPurpose(r).contact);
 for(const root of roots.reverse()){
  const buttons=diAll(root,ctl).filter(e=>diVisible(e)&&!e.disabled&&e.getAttribute('aria-disabled')!=='true');
  const labels=e=>[e.getAttribute('aria-label'),e.getAttribute('title'),diLabel(e),e.tagName==='INPUT'?e.value:''].filter(Boolean).map(s=>s.trim());
  const mark=e=>{const key=diDocumentId+'cookie'+diStableId(e);e.setAttribute('data-di-cookie-choice',key);return key;};
  const allow=buttons.find(e=>labels(e).some(x=>accept.test(x)));
  if(allow)return {action:'accept',marker:mark(allow),labels:labels(allow)};
  const deny=buttons.find(e=>labels(e).some(x=>reject.test(x)));
  if(deny)return {action:'reject',marker:mark(deny),labels:labels(deny)};
  const commit=buttons.find(e=>labels(e).some(x=>save.test(x)));
  if(!commit)continue;
  const rows=[];
  for(const e of diAll(root,sel)){
   if(e.getAttribute('role')&&diOne(e,'input[type=checkbox]'))continue;
   const native=e.matches('input[type=checkbox]');
   const visibleLabel=native?[...(e.labels||[])].find(diVisible):null;
   if(!diVisible(e)&&!visibleLabel)continue;
   const named=(e.getAttribute('aria-labelledby')||'').split(/\s+/).filter(Boolean).map(id=>diLabel(e.getRootNode().getElementById?.(id)||document.getElementById(id))).join(' ');
   let t=[e.getAttribute('aria-label'),named,visibleLabel&&diLabel(visibleLabel),e.getAttribute('title'),native?'':diLabel(e)].filter(Boolean).join(' ');
   if(!t)for(let p=diUp(e),n=0;p&&p!==root&&n<4;p=diUp(p),n++){if(diAll(p,sel).length!==1)break;if(diLabel(p)){t=diLabel(p).slice(0,160);break;}}
   const optional=/non[- ]essential|non[- ]necessary|optional|analytics|performance|functional|marketing|advertising|targeting|personalization|personalisation|social media|statistics|measurement|preference/i.test(t);
   const required=!optional&&/strictly necessary|essential|necessary|required|always active|required for/i.test(t);
   const state=native?e.checked:e.getAttribute('aria-checked');
   if(!optional&&!required||(!native&&!['true','false'].includes(state)))return {action:'unknown',labels:[t]};
   if(optional)rows.push({checked:state===true||state==='true',disabled:e.disabled||e.getAttribute('aria-disabled')==='true',marker:mark(diVisible(e)?e:visibleLabel),label:t});
  }
  if(!rows.length)continue; // Never commit settings when choices cannot be inspected.
  const checked=rows.find(r=>r.checked);
  if(checked)return {action:checked.disabled?'unknown':'off',...checked,labels:[checked.label]};
  return {action:'save',marker:mark(commit),labels:labels(commit)};
 }
 return null;
}""")

async def finish_cookie_preferences(frame):
    """Accept cookies when offered; otherwise reject or save optional choices off."""
    changed=False
    for _ in range(10):
        row=await frame.evaluate(_COOKIE_PREFERENCES_JS)
        if not row or row['action']=='unknown':
            if row: LOG.info('cookie preferences unresolved: %r',row.get('labels'))
            return changed
        control=frame.locator(f'[data-di-cookie-choice="{row["marker"]}"]')
        if await control.count()!=1:return changed
        await control.click(timeout=2500)
        LOG.info('cookie preferences action: %s %r',row['action'],row.get('labels'))
        changed=True
        if row['action'] in ('accept','reject','save'):return True
        await asyncio.sleep(.2)
    return changed


async def dismiss_overlay_once(page, protect_inquiry=False, attempted=None):
    from .submit import captcha_visible, blocked_page
    if await captcha_visible(page) or await blocked_page(page): return False
    attempted=attempted if attempted is not None else set()
    for frame in list(page.frames):
        try:
            if not await frame_visible(frame): continue
            controls=frame.locator('button,[role=button],input[type=button],a,[data-dismiss],[data-bs-dismiss],[tabindex][aria-label],[aria-label][title],[aria-label][data-action],[data-testid*=close i],[data-testid*=dismiss i],[class*=close i],[id*=close i],[class*=minimize i],[id*=minimize i],[class*=dismiss i],[id*=dismiss i]')
            rows=await controls.evaluate_all(OVERLAY_JS)
            rows.sort(key=lambda row: {'cookie acceptance':0,'cookie rejection':1,'cookie dismissal':2,'promotion dismissal':2,'chat dismissal':2,'cookie settings':3}.get(overlay_action(row,protect_inquiry),4))
            for row in rows:
                action=overlay_action(row,protect_inquiry)
                key=(id(frame),row['key'])
                if not action or key in attempted: continue
                button=controls.nth(row['index'])
                # Revalidate the live label after any possible re-render.
                try:
                    live_rows=await button.evaluate_all(OVERLAY_JS)
                    if len(live_rows)!=1 or overlay_action(live_rows[0],protect_inquiry)!=action or live_rows[0]['labels']!=row['labels'] or live_rows[0]['key']!=row['key']: continue
                    live=live_rows[0]['labels']
                    if await captcha_visible(page) or await blocked_page(page): return False
                    attempted.add(key)
                    await button.click(timeout=3000)
                    LOG.info('overlay control handled: %s %r',action,live)
                    if action=='cookie settings':
                        await asyncio.sleep(.2)
                        if not await captcha_visible(page) and not await blocked_page(page):
                            try: await finish_cookie_preferences(frame)
                            except Exception as exc: LOG.info('cookie preferences not completed: %s',type(exc).__name__)
                    return True
                except Exception as exc: LOG.info('overlay control not actionable: %s %r (%s)',action,row['labels'],type(exc).__name__)
            try:
                if await finish_cookie_preferences(frame): return True
            except Exception as exc:
                LOG.debug('cookie preference inspection unavailable: %s',type(exc).__name__)
        except Exception as exc: LOG.debug('overlay scan unavailable: %s',type(exc).__name__)
    return False


async def dismiss_overlays(page, limit=3, protect_inquiry=False):
    changed=False
    attempted=set()
    for _ in range(limit):
        if not await dismiss_overlay_once(page,protect_inquiry,attempted): break
        changed=True
        await asyncio.sleep(.15)
    return changed


async def register_overlay_handler_for_page(page):
    # Explicit scoped handling at CTA and submit stages avoids automatic
    # locator-handler re-entry while a banner's own control is being clicked.
    return None

async def register_overlay_handlers(context):
    for page in context.pages: await register_overlay_handler_for_page(page)
    context.on('page',lambda page:asyncio.create_task(register_overlay_handler_for_page(page)))

# Targeted pointer-obstruction recovery. This is deliberately separate from
# broad overlay discovery: a popup is eligible only if hit-testing proves it
# obstructs the particular action we're trying to take.
_POINTER_HIT_JS = r"""({x,y})=>{
 let e=document.elementFromPoint(x,y);
 for(let i=0;e?.shadowRoot&&i<12;i++){
   const inner=e.shadowRoot.elementFromPoint?.(x,y);
   if(!inner||inner===e)break;
   e=inner;
 }
 return e||null;
}"""
_FRAME_POINT_JS = r"""(e,{x,y})=>{
 const r=e.getBoundingClientRect();
 if(!r.width||!r.height||!e.offsetWidth||!e.offsetHeight)return null;
 // Convert parent viewport coordinates into the iframe's content viewport.
 const cx=(x-r.left)*e.offsetWidth/r.width-e.clientLeft;
 const cy=(y-r.top)*e.offsetHeight/r.height-e.clientTop;
 if(cx<0||cy<0||cx>=e.clientWidth||cy>=e.clientHeight)return null;
 return {x:cx,y:cy};
}"""
_BLOCKER_INFO_JS = with_dom(r"""(e,token)=>{
 const sel='[data-di-pointer-protected="'+token+'"]';
 const meta=n=>[n.id,n.getAttribute('class'),n.getAttribute('role'),n.getAttribute('title'),n.getAttribute('aria-label'),n.getAttribute('src')].filter(Boolean).join(' ');
 const parts=[];
 for(let p=e,n=0;p&&n<5&&!p.matches('html,body,main');p=diUp(p),n++){
   if(diClosest(p,sel)||diOne(p,sel))break;
   parts.push(meta(p));
   if(['fixed','absolute','sticky'].includes(getComputedStyle(p).position))parts.push('positioned-overlay');
 }
 return {protected:!!diClosest(e,sel),tag:e.tagName,context:parts.join(' ').slice(0,800),node:meta(e).slice(0,300)};
}""")

# Only local, ordinary dismissal or cookie controls, never accepting non-cookie terms, submitting
# forms, clicking a CAPTCHA, removing DOM, or closing the selected inquiry.
# Each candidate must be in an independent ancestor of the actual hit node,
# or inside the independently obstructing iframe. A broad page container
# containing the selected control/scope is disqualified.
_DISMISS_HIT_JS = with_dom(r"""(hit,cfg)=>{
 const sel='[data-di-pointer-protected="'+cfg.token+'"]';
 const protectedNode=e=>!!(diClosest(e,sel)||diOne(e,sel));
 const blocked=/captcha|verify (?:that )?you are human|security challenge|access denied|request blocked|cloudflare challenge/i;
 const popup=/dialog|modal|popup|pop-up|popover|overlay|lightbox|interstitial|notification|positioned-overlay/i;
 const promo=/incentive|promotion|newsletter|coupon|voucher|redemption|special offer|reward|sweepstakes|subscribe/i;
 const chat=diChat;
 const cookie=diPrivacy;
 const pureClose=/^(?:close|dismiss|minimi[sz]e|hide)(?: (?:the )?(?:chat(?:bot| window| notification| popup| bubble| prompt)?|notification|popup|pop-up|banner|dialog|cookie banner|privacy banner|cookie settings|cookie preferences|privacy settings|privacy preferences|preferences|offer|window|modal))?[.!]?$|^(?:end chat|[×✕✖✗x])[.!]?$/i;
 const noThanks=/^(?:no thanks|not now|maybe later|skip for now|dismiss offer)[.!]?$/i;
 const acceptCookie=/^(?:(?:accept|allow|agree to|enable)(?: all)? cookies(?: and continue)?|(?:accept|allow)(?: all(?: and continue)?)?|agree to all|i accept)[.!]?$/i;
 const rejectCookie=/^(?:reject|decline|deny|refuse|disable)(?: (?:all(?: (?:optional|non[- ]essential|non[- ]necessary|unnecessary))?|optional|non[- ]essential|non[- ]necessary|unnecessary|marketing|targeting|advertising|analytics))?(?: cookies| tracking)?[.!]?$|^(?:(?:use|allow|accept) (?:only )?|only )?(?:strictly )?(?:essential|necessary)(?: cookies)?(?: only)?[.!]?$|^(?:continue without accepting(?: cookies)?|continue with (?:only )?(?:essential|necessary) cookies|reject all|decline optional cookies|do not (?:accept|allow)(?: cookies)?|no thanks)[.!]?$/i;
 const settings=/^(?:manage (?:my |your )?(?:cookies|cookie (?:settings|preferences|choices)|consent(?: settings| preferences)?|preferences|privacy(?: choices| settings| preferences)?|settings)|(?:cookie|privacy|consent|tracking) (?:settings|preferences|choices)|customi[sz]e(?: (?:cookies|preferences|settings))?|change cookie preferences)[.!]?$/i;
 const forbidden=/\b(?:submit|send|buy|purchase|apply|agree|accept all|allow all|confirm|continue|next|sign up|subscribe|verify|unlock|claim|payment|login|sign in)\b/i;
 const meta=e=>[e.id,e.getAttribute('class'),e.getAttribute('role'),e.getAttribute('title'),e.getAttribute('aria-label'),e.getAttribute('src'),e.getAttribute('data-testid'),e.getAttribute('alt')].filter(Boolean).join(' ');
 const ctl='button,[role=button],a,input[type=button],[data-dismiss],[data-bs-dismiss],[aria-label],[title],[alt],[tabindex],[onclick],[class*="close" i],[id*="close" i],[class*="dismiss" i],[id*="dismiss" i],[class*="minimize" i],[id*="minimize" i],[class*="minimise" i],[class*="collapse" i],[id*="collapse" i]';
 let found=[],seen=new Set();
 function scan(root,frameRoot){
   if(!root||protectedNode(root))return;
   let rmeta=meta(root)+' '+cfg.context;
   const frames=diAll(root,'iframe,frame');
   if(frames.length<=4)rmeta+=' '+frames.map(meta).join(' ');
   const pos=getComputedStyle(root).position;
   const independent=frameRoot||popup.test(rmeta)||promo.test(rmeta)||chat.test(rmeta)||cookie.test(rmeta)||['fixed','absolute','sticky'].includes(pos);
   if(!independent||blocked.test(rmeta))return;
   // Avoid sweeping large normal layout containers. A frame's document body
   // is allowed only if its owner was itself the independently hit blocker.
   if(!frameRoot&&frames.length>4)return;
   const text=(root.innerText||'').slice(0,1200);
   const context=rmeta+' '+text;
   if(blocked.test(context))return;
   const purpose=diWidgetPurpose(root);
   const enclosing=diLocalWidget(root);
   if(purpose.lead||(enclosing&&diWidgetPurpose(enclosing).lead))return;
   const cookieWidget=purpose.cookie||(frameRoot&&cookie.test(rmeta)&&!diInquiry.test(text));
   const chatWidget=purpose.chat||(chat.test(meta(root))&&!diInquiry.test(text))||(frameRoot&&chat.test(rmeta)&&!diInquiry.test(text));
   const promoWidget=purpose.promo;
   if(!cookieWidget&&!chatWidget&&!promoWidget)return;
   for(const e of [root,...diAll(root,ctl)].slice(0,180)){
     if(seen.has(e)||!e.matches?.(ctl)||protectedNode(e)||!diLayoutVisible(e)||e.disabled||e.getAttribute('aria-disabled')==='true'||diClosest(e,'[inert]'))continue;
     const labels=[e.getAttribute('aria-label'),e.getAttribute('title'),e.innerText,e.value,e.getAttribute('alt')].filter(x=>x&&x.trim()).map(x=>x.trim().replace(/\s+/g,' '));
     const acceptance=cookieWidget&&!purpose.contact&&labels.some(x=>acceptCookie.test(x));
     const privacy=cookieWidget&&labels.some(x=>rejectCookie.test(x));
     if(labels.some(x=>forbidden.test(x)&&!(privacy&&rejectCookie.test(x))&&!(acceptance&&acceptCookie.test(x))))continue;
     // Never dispatch a native submitting/resetting control, even if it says
     // Close; a form-less button's default DOM type is not a form submit.
     if(e.form&&['submit','image','reset'].includes(e.type))continue;
     if(e.matches('input:not([type=button]),select,textarea,label,form,dialog,[role=dialog]'))continue;
     if(e.tagName==='A'&&!/^(?:#.*|javascript:\s*void\s*\(\s*0\s*\)\s*;?)?$/i.test(e.getAttribute('href')||''))continue;
     const hint=meta(e).replace(/([a-z0-9])([A-Z])/g,'$1 $2').replace(/[_-]/g,' ');
     const hasIcon=/\b(?:close|dismiss|minimize|minimise|collapse)\b/i.test(hint)||e.hasAttribute('data-dismiss')||e.hasAttribute('data-bs-dismiss');
     const close=labels.some(x=>pureClose.test(x))||(!labels.length&&hasIcon&&(/pointer/.test(getComputedStyle(e).cursor)||e.matches('button,[role=button],a,[data-dismiss],[data-bs-dismiss],[tabindex],[onclick]')));
     const decline=(promoWidget||chatWidget)&&labels.some(x=>noThanks.test(x));
     const preference=cookieWidget&&labels.some(x=>settings.test(x));
     if(!close&&!decline&&!acceptance&&!privacy&&!preference)continue;
     // Do not click an ancestor which contains a separate button/field;
     // a text-bearing modal container is not a button.
     if(diOne(e,'input,textarea,select,button,a,[role=button]'))continue;
     seen.add(e);
     const marker=cfg.token+'c'+diStableId(e);
     e.setAttribute('data-di-pointer-dismiss',marker);
     found.push({marker,key:diDocumentId+":"+diStableId(e),label:labels.join(' / ').slice(0,100)||hint.slice(0,100),kind:acceptance?'cookie acceptance':privacy?'privacy rejection':preference?'cookie settings':decline?'decline promotion':'close overlay',score:acceptance?40:privacy?30:preference?5:close?20:10});
   }
 }
 for(let p=hit,n=0;p&&n<8;p=diUp(p),n++){
   if(p.matches('html,body,main,header,footer,nav'))break;
   if(protectedNode(p))break;
   scan(p,false);
   if(found.length)break; // nearest independently obstructing shell only
 }
 if(!found.length&&cfg.independentFrame&&document.body&&!protectedNode(document.body))scan(document.body,true);
 return found.sort((a,b)=>b.score-a.score);
}""")

def _intersection(a,b):
    x=max(a['x'],b['x']); y=max(a['y'],b['y'])
    right=min(a['x']+a['width'],b['x']+b['width'])
    bottom=min(a['y']+a['height'],b['y']+b['height'])
    return dict(x=x,y=y,width=max(0,right-x),height=max(0,bottom-y))

async def dismiss_pointer_obstruction(page, control, *, protected_scope=None, attempted=None):
    """Dismiss at most one proven obstruction, without touching the inquiry.

    Called only after Playwright reports interception on a trial click.
    Inspect the actual pointer hit; follow open shadow roots and nested
    frames. Never dispatch the original control from this function.
    """
    from .submit import captcha_visible, blocked_page
    if await captcha_visible(page) or await blocked_page(page): return False
    token=uuid.uuid4().hex
    attempted=attempted if attempted is not None else set()
    handles=[]; marked=[]
    hit_chain=[]
    async def mark(handle):
        if handle is None: raise RuntimeError('protected control unavailable')
        handles.append(handle)
        await handle.evaluate('(e,t)=>e.setAttribute("data-di-pointer-protected",t)',token)
        marked.append(handle)
    try:
        node=await control.element_handle(timeout=700)
        await mark(node)
        if protected_scope is not None:
            scope=await protected_scope.element_handle(timeout=700)
            await mark(scope)
        frame=await node.owner_frame()
        if frame is None:return False
        box=await node.bounding_box()
        if not box:return False
        viewport=await page.evaluate('()=>({x:0,y:0,width:innerWidth,height:innerHeight})')
        box=_intersection(box,viewport)
        while frame.parent_frame:
            owner=await frame.frame_element()
            await mark(owner)
            owner_box=await owner.bounding_box()
            if not owner_box:return False
            box=_intersection(box,owner_box)
            frame=frame.parent_frame
        if not box['width'] or not box['height']:return False
        # Trial scrolling has already occurred. The centre of the clipped
        # visible rectangle is Playwright's usual click point. Never send a
        # coordinate click or hide/remove the covering node.
        point=dict(x=box['x']+box['width']/2,y=box['y']+box['height']/2)
        frame=page.main_frame
        independent=False; inherited=''
        for depth in range(10):
            h=await frame.evaluate_handle(_POINTER_HIT_JS,point)
            handles.append(h)
            hit=h.as_element()
            if hit is None:break
            info=await hit.evaluate(_BLOCKER_INFO_JS,token)
            if not info['protected']:
                chain_context=(inherited+' '+info['context']).strip()
                hit_chain.append((frame,hit,chain_context,independent))
            if info['tag'] not in ('IFRAME','FRAME'):break
            child=await hit.content_frame()
            p=await hit.evaluate(_FRAME_POINT_JS,point)
            if child is None or p is None:break
            if not info['protected']:
                # This iframe is not in the target's ancestry. Its content
                # is the obstruction; an exact dismissal inside it is local.
                independent=True
                inherited=(inherited+' '+info['context']).strip()
            frame,point=child,p
        if not hit_chain:return False
        for frame,hit,context,independent in reversed(hit_chain):
            if await captcha_visible(page) or await blocked_page(page):return False
            # Include the actual iframe URL when evaluating close controls,
            # but never log customer data or query strings.
            if independent:context=(context+' '+frame.url.split('?')[0]).strip()
            rows=await hit.evaluate(_DISMISS_HIT_JS,dict(token=token,context=context,independentFrame=independent))
            for row in rows[:4]:
                if row['key'] in attempted:continue
                loc=frame.locator(f'[data-di-pointer-dismiss="{row["marker"]}"]')
                try:
                    if await loc.count()!=1:continue
                    await loc.click(trial=True,timeout=2000)
                    # Re-evaluate from the original obstruction after the
                    # trial; DOM changes must not turn a close into another action.
                    fresh=await hit.evaluate(_DISMISS_HIT_JS,dict(token=token,context=context,independentFrame=independent))
                    if not any(x['marker']==row['marker'] and x['kind']==row['kind'] and x['label']==row['label'] for x in fresh):continue
                    if await captcha_visible(page) or await blocked_page(page):return False
                    # If the inquiry was re-rendered while testing the close,
                    # the old protection markers are no longer a valid proof.
                    if await control.get_attribute('data-di-pointer-protected',timeout=500)!=token:return False
                    if protected_scope is not None and await protected_scope.get_attribute('data-di-pointer-protected',timeout=500)!=token:return False
                    attempted.add(row['key'])
                    # Only one dispatched dismissal attempt; do not repeat a
                    # click that may already have taken effect.
                    try:
                        await loc.click(timeout=3000)
                    except Exception as ex:
                        LOG.info('obstruction dismissal dispatched or changed: %s',type(ex).__name__)
                    LOG.info('pointer blocker dismissal attempted kind=%s label=%r',row['kind'],row['label'])
                    if row['kind']=='cookie settings':
                        await asyncio.sleep(.2)
                        if not await captcha_visible(page) and not await blocked_page(page):
                            try: await finish_cookie_preferences(frame)
                            except Exception as exc: LOG.info('cookie preferences not completed: %s',type(exc).__name__)
                    return True
                except Exception as ex:
                    LOG.info('pointer blocker dismissal unavailable: %s',type(ex).__name__)
        LOG.info('pointer blocker observed; no safe localized dismissal found')
        return False
    except Exception as ex:
        LOG.info('pointer obstruction inspection unavailable: %s',type(ex).__name__)
        return False
    finally:
        for handle in marked:
            try:await handle.evaluate('(e,t)=>{if(e.getAttribute("data-di-pointer-protected")===t)e.removeAttribute("data-di-pointer-protected")}',token)
            except Exception:pass
        # Clear temporary candidate markers; no styles or other page state changed.
        for frame,_,_,_ in hit_chain:
            try:await frame.locator(f'[data-di-pointer-dismiss^="{token}"]').evaluate_all('(els)=>els.forEach(e=>e.removeAttribute("data-di-pointer-dismiss"))')
            except Exception:pass
        for handle in handles:
            try:await handle.dispose()
            except Exception:pass

async def trial_with_obstruction_recovery(page, control, *, deadline, protected_scope=None, max_dismissals=3, trial_timeout_ms=2500):
    """Trial only. Retry after a real, targeted dismissal or let failure propagate."""
    from .submit import captcha_visible, blocked_page
    changed=0
    attempted=set()
    while True:
        remaining=int((deadline-time.monotonic())*1000)
        if remaining<=0:raise TimeoutError('pointer actionability budget exhausted')
        if await captcha_visible(page):raise AccessRestricted('interactive challenge; stopped','blocked_captcha')
        if await blocked_page(page):raise AccessRestricted('access restricted; stopped')
        try:
            await control.click(trial=True,timeout=max(100,min(trial_timeout_ms,remaining)))
            return changed
        except Exception as exc:
            detail=str(exc)
            if 'intercepts pointer events' not in detail or changed>=max_dismissals:
                raise
            # Loading overlays are temporary, not candidates for dismissal.
            if re.search(r'loading.animation|app-loader|spinner|progressbar|aria-busy',detail,re.I):raise
            remaining=deadline-time.monotonic()
            if remaining<.5:raise
            try:
                dismissed=await asyncio.wait_for(dismiss_pointer_obstruction(page,control,protected_scope=protected_scope,attempted=attempted),timeout=min(remaining,8.0))
            except asyncio.TimeoutError:
                dismissed=False
            if not dismissed and re.search(r'cookie|privacymanager|ensModalWrapper|privacy.banner|consent.banner',detail,re.I):
                for frame in list(page.frames):
                    if time.monotonic()>=deadline: break
                    try:
                        if await frame_visible(frame) and await finish_cookie_preferences(frame):
                            dismissed=True
                            break
                    except Exception: continue
            if not dismissed and re.search(r'main-header|group-buttons-grid|<header\b|<nav\b', detail, re.I):
                # Normal UI recovery only; never hide the header or force-click.
                try:
                    await page.keyboard.press('Escape')
                    await page.mouse.move(1, 1)
                    await control.evaluate("e=>e.scrollIntoView({block:'center',inline:'nearest',behavior:'instant'})")
                    dismissed=True
                except Exception:
                    dismissed=False
            if not dismissed:raise exc
            changed+=1
            await asyncio.sleep(.2)
