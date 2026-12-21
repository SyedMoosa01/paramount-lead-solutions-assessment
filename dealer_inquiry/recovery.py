"""One inquiry attempt per selected branch; no retry after a dispatched action."""
import asyncio
import logging
import time
from dataclasses import dataclass, field
from .browser import AccessRestricted, ensure_document_access
from .form import prepare_lead, vehicle_specific_destination
from .submit import submit_inquiry, contact_hit, captcha_visible, blocked_page
from .vehicle import open_vehicle
from .inventory import url_key

LOG=logging.getLogger(__name__)

@dataclass
class RecoveryResult:
    page: object
    vehicle_url: str
    vehicle_title: str
    target: object = None
    outcome: tuple = ('no_form_found','no safe lead form found','','')
    attempts: list = field(default_factory=list)


async def restricted(context):
    for page in list(context.pages):
        if page.is_closed(): continue
        if await captcha_visible(page): return 'blocked_captcha','interactive challenge','',''
        if await blocked_page(page): return 'blocked_bot','access restricted','',''
    return None


async def recover_preflight(page, identity, capture, *, inventory_url, vehicle_url,
                            vehicle_title, deadline, dry_run, max_vehicles=3,on_attempt=None):
    """Own preparation and one authorized terminal action in a single flow.

    The legacy function name is retained for CLI imports. In dry-run mode
    submit_inquiry performs its non-dispatching preflight. In live mode this
    controller must stop once a terminal action might have been dispatched.
    """
    original=page
    context=page.context
    attempts=[]
    result=RecoveryResult(page,vehicle_url,vehicle_title,attempts=attempts)
    visited=[vehicle_url]
    reserve=0 if dry_run else 14

    def contact_observed():
        return bool(getattr(capture,'contact_observed',False) or any(contact_hit(h,identity) for h in capture.requests))

    async def stop():
        challenge=await restricted(context)
        if challenge:
            result.outcome=challenge
            return True
        if not dry_run and contact_observed():
            result.outcome=('submitted_unconfirmed','contact-bearing request observed; no additional action','','')
            return True
        return False

    async def reset_to(url):
        if await stop(): return False
        for extra in list(context.pages):
            if extra is not original and not extra.is_closed(): await extra.close()
        if original.is_closed(): return False
        result.page=original
        response=await original.goto(url,wait_until='domcontentloaded',timeout=7000)
        await ensure_document_access(original,response)
        if response and response.status>=400: return False
        if await stop(): return False
        return url_key(original.url)==url_key(url) or (url!=inventory_url and vehicle_specific_destination(url,original.url))

    async def record():
        target=result.target
        row={'vehicle_url':result.vehicle_url,'page_url':result.page.url,
             'source':target.source if target else '', 'status':result.outcome[0],
             'reason':result.outcome[1], 'fields_filled':list(dict.fromkeys(target.filled)) if target else [],
             'form_found':bool(target),'form_frame_url':target.frame.url if target else '',
             'form_signal':f'{"form" if target.native else "container"} score={target.score} source={target.source}' if target else ''}
        attempts.append(row)
        LOG.info('recovery attempt result %s',row)
        if on_attempt and target and result.outcome[0] not in ('ready_to_submit','confirmed','submitted_unconfirmed') and deadline-time.monotonic()>2:
            try: await asyncio.wait_for(on_attempt(result.page,len(attempts)),2)
            except Exception: pass

    async def attempt(excluded=()):
        if await stop(): return True
        remaining=deadline-time.monotonic()-reserve
        if remaining<=3: return True
        result.target=None
        result.page=original
        target=await prepare_lead(original,identity,budget_s=min(35,max(1,remaining-8)),exclude_sources=excluded)
        if target is not None: result.target,result.page=target,target.page
        if await stop():
            await record()
            return True
        if target is None:
            result.outcome=('no_form_found','no safe lead form found','','')
            await record()
            return False
        result.outcome=await submit_inquiry(target.page,identity,dry_run,capture.requests,
                                             target=target,contact_guard=contact_observed)
        await record()
        status,_,strategy,_=result.outcome
        # 'click' in a live result means the terminal action may have occurred,
        # even when the outcome is not confirmed. Do not navigate or try again.
        if not dry_run and (strategy or contact_observed()):
            if contact_observed() and status not in ('confirmed','submitted_unconfirmed','blocked_captcha','blocked_bot'):
                result.outcome=('submitted_unconfirmed','contact-bearing request observed; no additional action',strategy,'')
            return True
        return status in ('ready_to_submit','step_ready','confirmed','submitted_unconfirmed','blocked_captcha','blocked_bot')

    async def run():
        nonlocal result
        for number in range(min(2,max_vehicles)):
            if deadline-time.monotonic()<reserve+5 or await stop(): return
            LOG.info('inquiry vehicle %d',number+1)
            if await attempt(): return
            if result.target is not None:
                # Once a real inquiry is found, at most one different branch.
                # Reopening the same form on several vehicles is not recovery.
                source=result.target.discovery_key or result.target.source
                if deadline-time.monotonic()>reserve+15 and await reset_to(result.vehicle_url):
                    await attempt((source,))
                return
            if number+1>=min(2,max_vehicles) or deadline-time.monotonic()<reserve+18: return
            if not await reset_to(inventory_url): return
            alt_url,alt_title,_=await open_vehicle(original,inventory_url,exclude_urls=tuple(visited))
            if await stop(): return
            if not alt_url or url_key(alt_url) in {url_key(v) for v in visited}: return
            visited.append(alt_url)
            result=RecoveryResult(original,alt_url,alt_title,attempts=attempts)

    try:
        await asyncio.wait_for(run(),max(.1,deadline-time.monotonic()))
    except AccessRestricted as exc:
        result.outcome=(exc.status,str(exc),'','')
    except asyncio.TimeoutError:
        if not dry_run and contact_observed():
            result.outcome=('submitted_unconfirmed','deadline after contact-bearing request; no additional action','','')
        else:
            result.outcome=('failed','inquiry deadline expired; no further action','','')
    return result
