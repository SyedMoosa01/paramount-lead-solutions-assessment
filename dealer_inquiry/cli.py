import argparse
import asyncio
import logging
import json
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Optional

from playwright.async_api import async_playwright

from .browser import NetworkCapture, navigate, safe_screenshot, register_overlay_handlers, AccessRestricted
from .config import RunConfig, load_identity, validate_identity
from .recovery import recover_preflight
from .inventory import find_inventory
from .report import Result, write_result, format_run_summary, write_run_report
from .submit import submit_inquiry, contact_hit, captcha_visible, blocked_page
from .util import safe_domain, normalize_url
from .vehicle import open_vehicle


def write_artifact_text(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


async def run_one(input_url: str, config: RunConfig) -> Result:
    started = time.monotonic()
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    provisional_domain = safe_domain(input_url)
    artifact_dir = config.output_dir / timestamp / provisional_domain
    artifact_dir.mkdir(parents=True, exist_ok=True)
    result = Result(input_url=input_url, artifact_dir=str(artifact_dir))

    async def pipeline() -> Result:
        async with async_playwright() as playwright:
            browser = None
            context = None
            page = None
            try:
                try:
                    browser = await playwright.chromium.launch(
                        channel="chrome",
                        headless=not config.headed,
                    )
                except Exception:
                    browser = await playwright.chromium.launch(headless=not config.headed)

                context = await browser.new_context(
                    viewport={"width": 1366, "height": 900},
                    locale="en-US",
                    **({"service_workers": "block"} if config.dry_run else {}),
                )
                capture = NetworkCapture()
                capture.attach(context)
                identity = load_identity()
                def observe_contact(req):
                    if contact_hit({'post_data': (req.post_data or '') + ' ' + req.url}, identity):
                        capture.contact_observed = True
                if not config.dry_run:
                    context.on('request', observe_contact)
                if config.dry_run:
                    # No deliberate submission and block HTTP requests carrying the test contact
                    # during preflight (some custom widgets autosave on input/blur).
                    dry_identity = load_identity()
                    async def dry_run_guard(route):
                        req = route.request
                        data = (req.post_data or "") + " " + req.url
                        if contact_hit({"post_data": data}, dry_identity):
                            capture.guard_blocks += 1
                            logging.getLogger(__name__).info("dry-run contact-bearing HTTP request blocked")
                            await route.abort()
                        else:
                            await route.continue_()
                    await context.route("**/*", dry_run_guard)
                await register_overlay_handlers(context)

                page = await context.new_page()
                result.stage_reached='homepage'
                await navigate(page, input_url, config.navigation_timeout_ms)
                result.final_homepage = page.url
                result.artifact_dir = str(
                    config.output_dir / timestamp / safe_domain(page.url)
                )
                artifact_dir = Path(result.artifact_dir)
                artifact_dir.mkdir(parents=True, exist_ok=True)

                await safe_screenshot(page, artifact_dir / "01-homepage.png")
                result.stage_reached = "homepage"

                if await captcha_visible(page) or await blocked_page(page):
                    result.status = "blocked_captcha" if await captcha_visible(page) else "blocked_bot"
                    result.reason = "access restricted; stopped without further interaction"
                    write_artifact_text(artifact_dir / "failure.html", await page.content())
                    return result
                inventory_url, reason, _ = await find_inventory(page)
                if not inventory_url:
                    challenge = await captcha_visible(page)
                    blocked = await blocked_page(page)
                    result.status = "blocked_captcha" if challenge else "blocked_bot" if blocked else "no_inventory_found"
                    result.reason = "access restricted; stopped" if challenge or blocked else reason
                    await safe_screenshot(page, artifact_dir / "02-inventory-failure.png")
                    write_artifact_text(
                        artifact_dir / "failure.html",
                        await page.content(),
                    )
                    return result
                result.inventory_url = page.url
                result.stage_reached = "inventory"
                await safe_screenshot(page, artifact_dir / "02-inventory.png")

                vehicle_url, vehicle_title, vehicle_reason = await open_vehicle(page, inventory_url)
                if not vehicle_url:
                    result.status = "no_vehicle_found"
                    result.reason = vehicle_reason
                    await safe_screenshot(page, artifact_dir / "03-vehicle-failure.png")
                    write_artifact_text(
                        artifact_dir / "failure.html",
                        await page.content(),
                    )
                    return result
                result.vehicle_url = vehicle_url
                result.vehicle_title = vehicle_title
                result.stage_reached = "vehicle"
                await safe_screenshot(page, artifact_dir / "03-vehicle.png")

                async def preserve_attempt(attempt_page, number):
                    folder=artifact_dir / 'attempts'
                    folder.mkdir(parents=True,exist_ok=True)
                    write_artifact_text(folder / f'{number:02d}-failure.html',await attempt_page.content())
                    await safe_screenshot(attempt_page,folder / f'{number:02d}-failure.png')
                    for frame_no,frame in enumerate(attempt_page.frames):
                        if frame is attempt_page.main_frame: continue
                        try:
                            content=await asyncio.wait_for(frame.content(),.4)
                            write_artifact_text(folder / f'{number:02d}-frame-{frame_no:02d}.html',content)
                        except Exception: pass

                recovery = await recover_preflight(
                    page, identity, capture, inventory_url=inventory_url,
                    vehicle_url=vehicle_url, vehicle_title=vehicle_title,
                    deadline=started + config.timeout_s - 5, dry_run=config.dry_run,
                    on_attempt=preserve_attempt,
                )
                write_artifact_text(artifact_dir / "recovery_attempts.json",json.dumps(recovery.attempts,indent=2))
                page = recovery.page
                target = recovery.target
                result.vehicle_url, result.vehicle_title = recovery.vehicle_url, recovery.vehicle_title
                status, reason, strategy, confirmation = recovery.outcome
                if target is not None:
                    result.fields_filled = list(dict.fromkeys(target.filled))
                    result.form_signal = f"{'form' if target.native else 'container'} score={target.score} source={target.source}"
                    result.form_frame_url = target.frame.url
                    result.stage_reached = "form"
                    await safe_screenshot(page, artifact_dir / "04-form.png")
                else:
                    result.form_signal = "no_form_found"
                logging.getLogger(__name__).info('final network diagnostics %s',capture.diagnostic_summary())
                if config.dry_run and capture.guard_blocks and status == 'ready_to_submit':
                    reason += '; contact-bearing requests blocked during dry-run'
                result.status = status
                if status=='no_form_found':
                    prior=next((a for a in reversed(recovery.attempts) if a.get('form_found')),None)
                    if prior:
                        # Report the furthest observed stage, not the final unsuccessful retry.
                        result.status = prior['status']
                        reason = prior['reason'] + '; later recovery did not find a usable alternative'
                        result.stage_reached = 'form'
                        result.fields_filled = prior['fields_filled']
                        result.form_signal = prior['form_signal']
                        result.form_frame_url = prior['form_frame_url']
                        result.vehicle_url = prior['vehicle_url']
                        result.vehicle_title = ''  # Last vehicle's title may not match this evidence.
                result.reason = reason
                result.submit_strategy = strategy
                result.confirmation_text = confirmation
                # Report request metadata only; keep test contact data in memory.
                result.network_hits = [{k: v for k, v in h.items() if k != "post_data"} for h in capture.requests]
                if config.dry_run:
                    if status in ("ready_to_submit","step_ready"):
                        result.stage_reached = status
                elif strategy:
                    result.stage_reached = "submit"
                await safe_screenshot(page, artifact_dir / "05-submit.png")
                if status not in ("confirmed", "submitted_unconfirmed", "ready_to_submit"):
                    write_artifact_text(
                        artifact_dir / "failure.html",
                        await page.content(),
                    )
                return result
            except AccessRestricted as exc:
                result.status=exc.status
                result.reason=str(exc)
                if page is not None:
                    await safe_screenshot(page,Path(result.artifact_dir)/'access-restricted.png')
                    try: write_artifact_text(Path(result.artifact_dir)/'failure.html',await page.content())
                    except Exception: pass
                return result
            except asyncio.TimeoutError:
                result.status = "failed"
                result.reason = "timeout"
                result.stage_reached = "timeout"
                if page is not None:
                    artifact_dir = Path(result.artifact_dir)
                    await safe_screenshot(page, artifact_dir / "timeout.png")
                    write_artifact_text(
                        artifact_dir / "timeout.html",
                        await page.content(),
                    )
                return result
            except Exception as exc:
                logging.getLogger(__name__).exception("pipeline failed")
                result.status = "failed"
                result.reason = f"{type(exc).__name__}: {exc}"
                if page is not None:
                    artifact_dir = Path(result.artifact_dir)
                    await safe_screenshot(page, artifact_dir / "failure.png")
                    try:
                        write_artifact_text(
                            artifact_dir / "failure.html",
                            await page.content(),
                        )
                    except Exception:
                        pass
                return result
            finally:
                if context is not None:
                    await context.close()
                if browser is not None:
                    await browser.close()

    try:
        result = await asyncio.wait_for(pipeline(), timeout=config.timeout_s)
    except asyncio.TimeoutError:
        result.status = "failed"
        result.reason = "timeout"
        result.stage_reached = "timeout"

    result.duration_s = time.monotonic() - started
    result.network_hits = result.network_hits or []
    artifact_dir = Path(result.artifact_dir)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    write_result(result, artifact_dir)
    return result


async def run_urls(urls: list[str], config: RunConfig, workers: int) -> list[Result]:
    semaphore = asyncio.Semaphore(max(1, workers))

    async def guarded(url: str) -> Result:
        async with semaphore:
            return await run_one(url, config)

    return await asyncio.gather(*(guarded(url) for url in urls))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dealer-inquiry",
        description="Deterministically find and submit a test dealership inquiry",
    )
    parser.add_argument("url", nargs="?")
    parser.add_argument("--urls-file")
    parser.add_argument("--headed", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--authorized-submit", action="store_true", help="Enable live submission only for approved testing targets")
    parser.add_argument("--out", default="runs")
    parser.add_argument("--timeout", type=float, default=150)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--email", dest="test_email")
    parser.add_argument("--phone", dest="test_phone")
    parser.add_argument("--zip", dest="test_zip")
    parser.add_argument("--allow-marketing-consent", action="store_true",
                        help="Opt in to mandatory marketing contact only with authorization from the contact owner")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    import os
    os.environ["TEST_ALLOW_MARKETING_CONSENT"] = "1" if args.allow_marketing_consent else "0"
    if args.test_email:
        import os
        os.environ["TEST_EMAIL"] = args.test_email
    if args.test_phone:
        import os
        os.environ["TEST_PHONE"] = args.test_phone
    if args.test_zip:
        import os
        os.environ["TEST_ZIP"] = args.test_zip
    identity = load_identity()
    error = validate_identity(identity)
    if error:
        print(f"Error: {error}")
        return 2

    if args.url and args.urls_file:
        print("Error: provide URL or --urls-file, not both")
        return 2
    if not args.url and not args.urls_file:
        print("Error: provide URL or --urls-file")
        return 2

    urls: list[str] = []
    if args.url:
        urls = [args.url]
    else:
        path = Path(args.urls_file)
        if not path.exists():
            print(f"Error: URL file not found: {path}")
            return 2
        urls = [
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ]

    # Default to preflight; a real submission must be expressly enabled.
    if args.authorized_submit:
        unique = {}
        for url in urls:
            host = safe_domain(normalize_url(url)).removeprefix("www.")
            unique.setdefault(host, url)
        urls = list(unique.values())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = RunConfig(
        timeout_s=args.timeout,
        headed=args.headed,
        dry_run=not args.authorized_submit,
        output_dir=Path(args.out),
    )
    run_started = time.monotonic()
    results = asyncio.run(run_urls(urls, config, args.workers))
    elapsed = time.monotonic() - run_started
    print("\n" + format_run_summary(results, dry_run=config.dry_run, elapsed=elapsed))
    try:
        report_path = write_run_report(results, Path("reports"), dry_run=config.dry_run, elapsed=elapsed)
        print(f"\nHTML report: {report_path.resolve()}")
        print(f"Open in browser: {report_path.resolve().as_uri()}")
        try:
            if not webbrowser.open(report_path.resolve().as_uri()):
                print("Could not open the browser automatically. Open the saved report file manually.")
        except (OSError, webbrowser.Error) as exc:
            logging.getLogger(__name__).warning("Report saved, but browser could not open: %s", exc)
    except OSError as exc:
        logging.getLogger(__name__).error("Could not save run report: %s", exc)
    return 0
