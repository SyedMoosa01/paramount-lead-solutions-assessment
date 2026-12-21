"""Submit only the exact inquiry selected and verified by form.py.
A dry run never activates a submit control or invokes native submission.
"""
import asyncio
import logging
import re
import time
from collections import Counter
from urllib.parse import unquote,unquote_plus,urlsplit
from playwright.async_api import Page
from .config import Identity
from .form import LeadTarget, selected_target, required_problems, MARK, words
from .util import normalized_text
from .browser import dismiss_overlays, with_dom, frame_visible, trial_with_obstruction_recovery

LOG=logging.getLogger(__name__)
SUCCESS_RE=re.compile(r'\b(?:thank you|thanks)\s*(?:for (?:your |the )?(?:inquiry|enquiry|interest|request|message|contacting|submitting|reaching out)|[!.,]|$)|\b(?:your |we have )?(?:inquiry|enquiry|message|request|submission|information) (?:has been |was |is |successfully )?(?:received|sent|submitted|complete)|\bwe(?:[’\']ll| will) (?:be in touch|contact you|respond|reach out)|\b(?:successfully submitted|successfully sent|submission successful)\b',re.I)
# Compatibility helper: legacy tests use these isolated phrases. Outcome uses stricter evidence.
LEGACY_RE=re.compile(r"thank you|thanks|we.?ll be in touch|received|has been sent|successfully|submitted|one of our|will contact you",re.I)
ERROR_RE=re.compile(r'\b(?:required|invalid|please (?:enter|provide|fix)|not valid|unable to (?:send|submit)|submission failed|something went wrong)\b',re.I)

def success_text(text):
    m=LEGACY_RE.search(normalized_text(text)); return m.group(0) if m else ''

def success_text_diff(before_text,after_text):
    before=Counter(LEGACY_RE.findall(normalized_text(before_text)))
    after=LEGACY_RE.findall(normalized_text(after_text))
    count=Counter()
    for phrase in after:
        count[phrase]+=1
        if count[phrase]>before[phrase]: return phrase
    return ''

async def captcha_visible(page):
    # Explicit interactive challenge surfaces only; a privacy badge alone is not proof of a challenge.
    for frame in list(page.frames):
        try:
            widgets=frame.locator("iframe[src*='recaptcha/api2/anchor'],iframe[src*='recaptcha/enterprise/anchor'],iframe[src*='recaptcha/api2/bframe'],iframe[src*='recaptcha/enterprise/bframe'],iframe[src*='hcaptcha'],iframe[src*='challenges.cloudflare.com'],iframe[src*='captcha-delivery.com/captcha/'],iframe[title*='DataDome CAPTCHA' i],[role=checkbox][aria-label*='robot' i],#recaptcha-anchor")
            for i in range(min(await widgets.count(),20)):
                w=widgets.nth(i)
                if not await w.is_visible(): continue
                box=await w.bounding_box(timeout=500)
                if not box: continue
                src=await w.get_attribute('src') or ''
                if re.search(r'(?:[?&]size=invisible|/badge)',src,re.I): continue
                if box['width']>=40 and box['height']>=35: return True
        except Exception: continue
    return False

async def blocked_page(page):
    try:
        t=normalized_text(await page.title())
        head=normalized_text(await page.locator('body').inner_text(timeout=1500))[:1000]
        return bool(re.search(r'^(?:access denied|forbidden|just a moment|verify you are human|request blocked|attention required)\b',t) or re.match(r'^(?:access denied|forbidden|verify you are human|request blocked)\b',head))
    except Exception: return False

# The DOM property button.type defaults to "submit" even without a form.
# It is never sufficient evidence by itself. Scope, ownership and purpose must agree.
CONTROL_JS=with_dom(r'''(els,config)=>els.flatMap((e,i)=>{
 const {scopeMarker,ownerMarker,ownerSafe}=config;
 const root=e.getRootNode(),selector='[data-di-lead-scope="'+scopeMarker+'"]';
 // A dialog/container can be focusable, labeled and clickable. That does NOT
 // make it a terminal control. Reject ancestors of the selected form and
 // any apparent candidate that contains another editing/action surface.
 if(e.matches('dialog,[role=dialog],[role=alertdialog],[aria-modal=true],form,fieldset,[role=group]')||diOne(e,selector))return [];
 if(diOne(e,'input:not([type=hidden]),textarea,select,button,a,[role=button]'))return [];
 let s=diClosest(e,selector)||(e.form?.matches(selector)?e.form:null);
 let p=e;while(!s&&p){if(p.getAttribute?.('data-di-lead-scope')===scopeMarker)s=p;p=diUp(p);}
 let dialogFooter=false;
 if(!s){
   const chosen=diOne(document,selector);
   const dialog=chosen&&diClosest(chosen,'dialog,[role=dialog],[aria-modal=true]');
   if(!dialog||diClosest(e,'dialog,[role=dialog],[aria-modal=true]')!==dialog||e.form||diClosest(e,'form'))return [];
   const others=diAll(dialog,'input:not([type=hidden]),textarea,select').filter(x=>diLayoutVisible(x)&&!['submit','button','reset','image'].includes(x.type)&&!diClosest(x,selector));
   if(others.length)return [];
   s=chosen;dialogFooter=true;
 }
 const actualOwner=e.form||diClosest(e,'form');
 const owned=s.tagName==='FORM'&&e.form===s;
 const sharedOwner=!!(actualOwner&&ownerMarker&&actualOwner.getAttribute('data-di-native-owner')===ownerMarker);
 if(!dialogFooter){
  if(s.tagName==='FORM'){if(!owned&&actualOwner!==s)return [];}
  else {let p=e;while(p&&p!==s)p=diUp(p);if(!p||(actualOwner&&(!sharedOwner||!ownerSafe)))return [];}
 }
 if(diClosest(e,'[inert]'))return [];
 // Non-native custom controls must be genuine click affordances, not
 // ordinary navigation, label text, or arbitrary layout elements.
 if(e.tagName==='A'&&!/^(?:#.*|javascript:\s*void\s*\(\s*0\s*\)\s*;?)?$/i.test(e.getAttribute('href')||''))return [];
 if(!e.matches('button,input,[role=button],a[onclick],a[role=button],[onclick],[data-action],[tabindex]')&&!(getComputedStyle(e).cursor==='pointer'&&e.children.length<3&&!diOne(e,'button,a,input,[role=button]')))return [];
 // Only positive inquiry labels can qualify a control in a shared native owner.
 // Never use native requestSubmit or Enter for a nested visual scope.
 const r=e.getBoundingClientRect(),cs=getComputedStyle(e);
 const hidden=!diLayoutVisible(e);
 const labels=[e.getAttribute('aria-label'),e.innerText||e.textContent,e.value,e.getAttribute('title'),e.getAttribute('alt')].filter(x=>x&&x.trim());
 const marker=diDocumentId+'c'+diStableId(e);e.setAttribute('data-di-submit',marker);
 return [{marker,type:e.type||'',explicit:e.getAttribute('type')||'',tag:e.tagName,owned,hidden,disabled:!!e.disabled||e.getAttribute('aria-disabled')==='true',labels}];
})''')

SUBMIT_NEGATIVE=re.compile(r'\b(?:cancel|close|reset|clear|search|subscribe|back|chat|call|print|finance|credit|trade|schedule|test drive|buy|reserve|deposit|payment|change|edit|modify|remove|delete|previous|next|continue|skip|friend|share|unsubscribe|learn more|privacy|terms|cookie|log in|sign in|opt out|decline|reject|accept all|coverage quote|warranty quote|protection package|window sticker)\b',re.I)
SUBMIT_POSITIVE=re.compile(r'\b(?:submit|send|confirm|request|inquire|enquire|contact|ask|check availability|i.?m interested|i am interested|express interest|(?:get|unlock|request) (?:[a-z0-9]+ ){0,5}(?:price|pricing|quote|information|info))\b',re.I)

def submit_control_rank(row):
    """Return a positive score only for a plausible terminal control."""
    raw=[str(x) for x in row.get('labels',[]) if str(x).strip()]
    # A short aria-label on a whole dialog must not hide its long form body.
    if not row.get('owned') and any(len(x)>120 or len(x.splitlines())>2 for x in raw): return 0
    labels=[words(x) for x in raw if words(x)]
    if any(SUBMIT_NEGATIVE.search(label) for label in labels): return 0
    explicit=row.get('explicit','').lower()
    owned=bool(row.get('owned')) and row.get('type') in ('submit','image')
    if explicit in ('reset',): return 0
    positive=any(SUBMIT_POSITIVE.search(label) for label in labels)
    if positive: return 8+(4 if owned else 0)+(2 if explicit in ('submit','image') else 0)
    # A real selected-form native submitter can disclose a price as its
    # completion action, even when type='submit' is implicit.
    if owned and any(re.fullmatch(r'(?:reveal|show|see|display|unlock) (?:the |your |our )?(?:vehicle |dealer )?(?:price|pricing)',label) for label in labels):
        return 12+(2 if explicit in ('submit','image') else 0)
    # An explicitly declared native submit is meaningful even if its label is
    # unconventional; arbitrary/default button types are not.
    if owned and not any(re.search(r'\b(?:get started|start purchase|start checkout|continue shopping|select|choose|view|learn|details|more)\b',label) for label in labels):
        if explicit in ('submit','image'): return 6
        # HTML default-submit is a genuine form-owned control, but only use
        # it when its ordinary label explicitly describes completion.
        if explicit=='' and any(re.fullmatch(r'(?:done|finish|complete|ok)',label) for label in labels): return 4
    return 0

def step_control_rank(row):
    """Recognize an ambiguous forward step, not a proven terminal submit.

    Ownership and a bounded forward-only label are required. A real HTML
    button can still send data through JavaScript, regardless of its type.
    """
    if not row.get('owned') or row.get('tag') not in ('BUTTON','INPUT'): return 0
    if row.get('type') not in ('button','submit') or row.get('explicit')=='reset': return 0
    raw=[str(v) for v in row.get('labels',[]) if str(v).strip()]
    if not raw or any(len(v)>120 or len(v.splitlines())>2 for v in raw): return 0
    labels=[words(v) for v in raw if words(v)]
    # Exact, neutral forward label only. Never classify 'continue to
    # payment', 'next finance step', etc. as an inquiry navigation control.
    return 5 if labels and all(re.fullmatch(r'(?:continue|next|next step|continue to next step)',v) for v in labels) else 0


async def _submit_rows(target):
    if not target: return []
    try:
        from .form import refresh_selected_scope
        if not await refresh_selected_scope(target): return []
        return await target.frame.locator('button,input[type=submit],input[type=button],input[type=image],[role=button],a[onclick],a[role=button],[onclick],[data-action],[tabindex][aria-label],div[aria-label],span[aria-label]').evaluate_all(CONTROL_JS,dict(scopeMarker=target.marker,ownerMarker=target.owner_marker,ownerSafe=target.owner_safe))
    except Exception as exc:
        LOG.info('submit scope unavailable: %s',type(exc).__name__)
        return []

async def control_states(target):
    rows=await _submit_rows(target)
    for row in rows:
        loc=target.frame.locator(f'[data-di-submit="{row["marker"]}"]')
        try:
            row['layout_hidden']=row['hidden']
            row['hidden']=not await loc.is_visible()
            row['disabled']=not await loc.is_enabled()
        except Exception:
            row['hidden']=True
        row['locator']=loc
    return rows


async def ranked_controls(target):
    ranked=[]
    for row in await control_states(target):
        terminal=submit_control_rank(row)
        step=step_control_rank(row) if not terminal else 0
        kind='click' if terminal else 'step' if step else 'rejected'
        LOG.info('submit candidate labels=%r owner=%s explicit=%r effective=%r layout_hidden=%s playwright_visible=%s disabled=%s score=%s kind=%s',row['labels'],row['owned'],row['explicit'],row['type'],row.get('layout_hidden'),not row['hidden'],row['disabled'],terminal or step,kind)
        if (terminal or step) and not row['hidden']:
            ranked.append((terminal or step,kind,row['locator']))
    # Do not substitute a generic forward step for a known terminal
    # control merely because that terminal is disabled or obstructed.
    terminals=[row for row in ranked if row[1]=='click']
    return sorted(terminals or ranked,key=lambda row:-row[0])


async def submit_controls(page,target=None):
    target=target or selected_target(page)
    if not target: return []
    return [loc for _,kind,loc in await ranked_controls(target) if kind=='click']


def network_email_hit(network_hits,email):
    needle=email.strip().casefold()
    if not needle: return False
    for hit in network_hits:
        data=str(hit.get('post_data') or '')
        if any(needle in value.casefold() for value in (data,unquote(data),unquote_plus(data))): return True
    return False


def successful_network_hit(network_hits,email):
    return any(network_email_hit([h],email) and isinstance(h.get('status'),int) and 200<=h['status']<400 for h in network_hits)


def contact_hit(h,identity):
    data=unquote_plus(str(h.get('post_data') or ''))
    if network_email_hit([h],identity.email): return True
    digits=re.sub(r'\D','',identity.phone)
    return bool(digits and re.search(r'(?<!\d)'+r'\D{0,4}'.join(digits)+r'(?!\d)',data))


def plausible_lead_hit(h,identity):
    if not contact_hit(h,identity): return False
    data=unquote_plus(str(h.get('post_data') or '')).lower()
    return bool(re.search(r'\b(?:lead|inquiry|enquiry|contact|availability|quote|request|vehicle)\b',str(h.get('url') or ''),re.I) or ('test' in data and 'lead' in data) or 'automated test inquiry' in data)


async def snapshot(page):
    out=[]
    for frame in list(page.frames):
        try:
            if not await frame_visible(frame): continue
            body=await frame.evaluate(with_dom("()=>diText(document.body)"))
            # Keep lines intact to avoid constructing phrases from unrelated elements.
            out.extend(normalized_text(line) for line in body.splitlines() if line.strip())
        except Exception: continue
    return Counter(out)


def new_confirmation(before,after):
    for line,n in (after-before).items():
        if n and SUCCESS_RE.search(line) and not ERROR_RE.search(line):
            # A bare 'Thank you!' is meaningful only if it is new, not a static footer.
            return line[:300]
    return ''


def explicit_success_route(before_url,after_url):
    if before_url==after_url: return False
    path=urlsplit(after_url).path.lower()
    return bool(re.search(r'(?:^|[/_-])(?:thank[-_]?you|submission[-_]?success|inquiry[-_]?confirmation|success|confirmation)(?:[/_.-]|$)',path))


async def choose_strategy(target,identity=None):
    """Trial the best scoped terminal or possible intermediate control."""
    from .form import loading_visible
    deadline=time.monotonic()+16
    attempted={}
    dismissals=0
    waiting_loader=False
    while time.monotonic()<deadline:
        if waiting_loader:
            if await loading_visible(target.page):
                await asyncio.sleep(.3)
                continue
            waiting_loader=False
            LOG.info('loading indicator cleared; reacquiring live inquiry control')
        controls=await ranked_controls(target)
        LOG.info('scoped inquiry controls found=%d',len(controls))
        for _,kind,control in controls:
            remaining=int((deadline-time.monotonic())*1000)
            if remaining<=0: break
            marker=None
            try:
                marker=await control.get_attribute('data-di-submit',timeout=min(remaining,1000))
                if attempted.get(marker,0)>=2 or not await control.is_enabled(timeout=min(remaining,1000)): continue
                attempted[marker]=attempted.get(marker,0)+1
                changed=await trial_with_obstruction_recovery(
                    target.page,control,deadline=min(deadline,time.monotonic()+10),
                    protected_scope=target.scope,max_dismissals=max(0,3-dismissals))
                if changed:
                    dismissals+=changed
                    # Dismissal can trigger re-render or reset a value. Check
                    # the same vehicle/form and reacquire its live controls.
                    if identity is not None:
                        problems=await required_problems(target,identity)
                        if problems:
                            LOG.info('inquiry invalid after blocker dismissal: %s',problems)
                            return '',None
                    attempted.clear()
                    LOG.info('pointer blocker cleared; reacquiring verified inquiry control')
                    break
                # Recheck even when a previous dismissal caused a stale
                # locator and the helper raised before returning its count.
                if identity is not None:
                    scope_marker=target.marker
                    problems=await required_problems(target,identity)
                    if problems:
                        LOG.info('inquiry invalid before readiness: %s',problems)
                        return '',None
                    if target.marker!=scope_marker or await control.count()!=1:
                        attempted.clear()
                        break
                    if not await control.is_visible() or not await control.is_enabled():
                        break
                LOG.info('inquiry control actionable kind=%s',kind)
                return kind,control
            except Exception as exc:
                detail=str(exc)
                LOG.info('inquiry actionability failed kind=%s: %s',kind,detail[:2400])
                if await captcha_visible(target.page) or await blocked_page(target.page): return '',None
                if 'intercepts pointer events' in detail:
                    if re.search(r'loading.animation|app-loader|spinner|progressbar|aria-busy',detail,re.I) or await loading_visible(target.page):
                        waiting_loader=True
                        LOG.info('inquiry control covered by a loading indicator; wait without forcing')
                        break
                # A stable unrelated obstruction is not retried forever.
                if marker and not re.search(r'not enabled|not stable|detached',detail,re.I):
                    attempted[marker]=2
        await asyncio.sleep(.3)
    return '',None


async def keyboard_fallback(target, identity):
    """Choose a verified single-line inquiry field for one ordinary Enter key.

    Do not use Enter to circumvent a disabled/covered submit control, an
    unrelated form owner, an access challenge, or a subscription workflow.
    """
    from .form import live_field, refresh_selected_scope, loading_visible
    if not await refresh_selected_scope(target):
        return None
    if target.owner_marker and not target.owner_safe:
        return None
    if re.search(r'\b(?:newsletter|subscribe|subscription|price (?:drop )?alert|checkout|credit application|finance application)\b',
                 words(target.source+' '+target.form_purpose)):
        return None
    if await captcha_visible(target.page) or await blocked_page(target.page) or await loading_visible(target.page):
        return None
    if await required_problems(target,identity):
        return None
    # When an ordinary terminal/step control exists but is obstructed or
    # disabled, keyboard submission is not a substitute for resolving it.
    rows=await control_states(target)
    for row in rows:
        rank=submit_control_rank(row) or step_control_rank(row)
        if rank and (row['disabled'] or not row['hidden']):
            return None
        if row.get('owned') and row.get('type') in ('submit','image'):
            if not submit_control_rank(row):
                return None
    for field in reversed(target.fields):
        if field.kind not in ('name','first_name','last_name','email','phone','zip'):
            continue
        try:
            loc=await live_field(target,field)
            if await loc.count()!=1 or not await loc.is_visible() or not await loc.is_enabled():
                continue
            own=await loc.evaluate(with_dom(r"""(e,cfg)=>{
                if(e.tagName!=='INPUT'||!['text','email','tel','number','search','url'].includes(e.type)||e.readOnly||diClosest(e,'[inert]'))return false;
                const scope=diClosest(e,'[data-di-lead-scope="'+cfg.marker+'"]');
                if(!scope)return false;
                const owner=e.form||diClosest(e,'form');
                if(owner && owner!==scope &&
                   (!cfg.ownerSafe||owner.getAttribute('data-di-native-owner')!==cfg.ownerMarker))return false;
                if(owner){
                    const defaultSubmit=[...owner.elements].find(x=>x.type==='submit'||x.type==='image');
                    if(defaultSubmit&&(defaultSubmit.disabled||defaultSubmit.getAttribute('aria-disabled')==='true'))return false;
                }
                return true;
            }"""),dict(marker=target.marker,ownerMarker=target.owner_marker,ownerSafe=target.owner_safe))
            if not own:
                continue
            # Non-dispatching check: the field is an actual usable control,
            # not an obscured form or hidden target.
            await loc.click(trial=True,timeout=1500)
            LOG.info('verified inquiry input available for keyboard fallback kind=%s',field.kind)
            return loc
        except Exception:
            continue
    return None


async def outcome(page,before_text,network_hits,identity,*,before_url=None):
    # Backward-compatible helper; actual runs provide the pre-action URL and a scoped target.
    if await captcha_visible(page): return 'blocked_captcha','interactive challenge',''
    if await blocked_page(page): return 'blocked_bot','access restricted',''
    before=before_text if isinstance(before_text,Counter) else Counter(normalized_text(x) for x in before_text.splitlines() if x.strip())
    after=await snapshot(page)
    confirmation=new_confirmation(before,after)
    if confirmation: return 'confirmed','',confirmation
    if before_url and explicit_success_route(before_url,page.url): return 'confirmed','','new submission confirmation URL'
    hit=next((h for h in network_hits if plausible_lead_hit(h,identity) and isinstance(h.get('status'),int) and 200<=h['status']<400),None)
    if hit: return 'submitted_unconfirmed','HTTP response without explicit site confirmation',''
    if any(contact_hit(h,identity) for h in network_hits): return 'submitted_unconfirmed','contact-bearing request observed; no confirmation',''
    return 'failed','no explicit submission confirmation',''


async def submit_inquiry(page,identity,dry_run,network_hits,target=None,contact_guard=None):
    target=target or selected_target(page)
    if not target: return 'failed','no selected inquiry form','',''
    page=target.page
    if await captcha_visible(page): return 'blocked_captcha','interactive challenge','',''
    if await blocked_page(page): return 'blocked_bot','access restricted','',''
    problems=await required_problems(target,identity)
    if problems and any('identity not verified' in p or 'field disappeared' in p or 'validation error' in p for p in problems):
        from .form import replay_identity_fields
        await replay_identity_fields(target,identity)
        problems=await required_problems(target,identity)
    if problems:
        LOG.info('inquiry not ready: %s','; '.join(problems))
        return 'validation_error','; '.join(problems),'',''
    LOG.info('prepared inquiry field verification: verified')
    strategy,control=await choose_strategy(target,identity)
    if not strategy:
        if await captcha_visible(page): return 'blocked_captcha','interactive challenge','',''
        if await blocked_page(page): return 'blocked_bot','access restricted','',''
        problems=await required_problems(target,identity)
        if problems:return 'validation_error','; '.join(problems),'',''
        control=await keyboard_fallback(target,identity)
        if control is None:
            return 'failed','no actionable terminal inquiry control; see actionability log','',''
        strategy='enter'
    # Do not acquire another marker or perform another trial after a
    # successful trial. Dry run reports readiness, never a submitted lead.
    LOG.info('selected inquiry submission strategy=%s dry_run=%s',strategy,dry_run)
    if dry_run:
        if strategy=='step':
            return 'step_ready','forward control actionable; may transmit information; next step and final submission unverified',strategy,''
        if strategy=='enter':
            return 'step_ready','verified inquiry fields; Enter fallback available, keyboard submission unverified',strategy,''
        return 'ready_to_submit','preflight only; submission not tested',strategy,''
    # Stop if any apparent lead request was already generated during form preparation.
    if any(contact_hit(h,identity) for h in network_hits) or (contact_guard and contact_guard()): return 'submitted_unconfirmed','possible earlier contact-bearing request; no additional action','',''
    before=await snapshot(page); before_url=page.url
    previous={id(h) for h in network_hits}
    if any(contact_hit(h,identity) for h in network_hits) or (contact_guard and contact_guard()):
        return 'submitted_unconfirmed','contact-bearing request before dispatch; no additional action','',''
    # Exactly one dispatched submission attempt. An ambiguous click is NOT safe to retry.
    try:
        if strategy=='enter':
            await control.press('Enter',timeout=4000)
        else:
            await control.click(timeout=4000)
    except Exception as exc:
        LOG.info('submission action returned %s; monitoring without retry',str(exc)[:2000])
    deadline=time.monotonic()+10
    last=('failed','no confirmation signal','')
    while time.monotonic()<deadline:
        new_hits=[h for h in network_hits if id(h) not in previous]
        last=await outcome(page,before,new_hits,identity,before_url=before_url)
        if last[0] in ('confirmed','blocked_captcha','blocked_bot'): break
        await asyncio.sleep(.35)
    status,reason,confirmation=last
    if strategy=='step' and status=='failed':
        # No positive submission evidence. A different DOM may merely be
        # an intermediate step. Stop; an additional click could duplicate
        # an unobserved submission.
        try:
            changed=page.url!=before_url or await snapshot(page)!=before
        except Exception:
            changed=False
        return 'step_unconfirmed',('UI changed after authorized forward action; final submission unverified' if changed else 'authorized forward action; no confirmed submission; no additional click'),strategy,''
    if status=='failed':
        try:
            problems=await required_problems(target,identity)
            if any('validation error' in p or 'required field' in p for p in problems): status,reason='validation_error','; '.join(problems)
        except Exception: pass
    return status,reason,strategy,confirmation


async def fix_visible_validation_errors(page):
    # Retained for compatibility: never guess values or retry an ambiguous live submission.
    return False
