from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
import json
from datetime import datetime
from html import escape
from urllib.parse import urlsplit
from uuid import uuid4


@dataclass
class Result:
    input_url: str = ""
    final_homepage: str = ""
    status: str = "failed"
    reason: str = ""
    stage_reached: str = ""
    inventory_url: str = ""
    vehicle_title: str = ""
    vehicle_url: str = ""
    form_frame_url: str = ""
    form_signal: str = ""
    fields_filled: list[str] = field(default_factory=list)
    submit_strategy: str = ""
    network_hits: list[dict[str, Any]] = field(default_factory=list)
    confirmation_text: str = ""
    duration_s: float = 0.0
    artifact_dir: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def write_result(result: Result, artifact_dir: Path) -> Path:
    artifact_dir.mkdir(parents=True, exist_ok=True)
    path = artifact_dir / "result.json"
    path.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
    return path


def console_line(result: Result) -> str:
    return (
        f"{result.input_url} | {result.status} | {result.stage_reached or '-'} | "
        f"{result.duration_s:.1f}s | {result.inventory_url or '-'} | "
        f"{result.vehicle_title or '-'} | {result.form_signal or '-'}"
    )


def batch_summary(results: list[Result]) -> str:
    lines = ["status | count"]
    counts: dict[str, int] = {}
    for result in results:
        counts[result.status] = counts.get(result.status, 0) + 1
    for status in sorted(counts):
        lines.append(f"{status} | {counts[status]}")
    confirmed = sum(result.status == "confirmed" for result in results)
    lines.append(f"confirmed | {confirmed}")
    unconfirmed = sum(result.status == "submitted_unconfirmed" for result in results)
    lines.append(f"submitted_unconfirmed | {unconfirmed}")
    lines.append(f"confirmed_submission_count | {confirmed}")
    return "\n".join(lines)

def _report_domain(url):
    try:
        return (urlsplit(url if "://" in url else "//" + url).hostname or url).removeprefix("www.")
    except ValueError:
        return url


def _report_stages(result, dry_run):
    # Report only the stages supported by the observed per-site result.
    # Live reports count confirmed submissions separately from preflight.
    return (
        bool(result.final_homepage),
        bool(result.vehicle_url),
        bool(result.form_signal and result.form_signal != "no_form_found"),
        result.status == ("ready_to_submit" if dry_run else "confirmed"),
    )


def _last_stage_text(result, dry_run):
    if result.status in ("blocked_bot", "blocked_captcha"):
        return "Restricted"
    if dry_run and result.status == "step_ready":
        return "Step only"
    if not dry_run and result.status in ("submitted_unconfirmed", "step_unconfirmed"):
        return "Unconfirmed"
    return "Yes" if _report_stages(result, dry_run)[-1] else "No"


def _short_reason(result):
    """Summarize the recorded outcome without copying raw debug logs."""
    status = result.status
    reason = (result.reason or "").lower()
    if status in ("ready_to_submit", "confirmed"):
        return "-"
    if status == "blocked_captcha":
        return "CAPTCHA challenge"
    if status == "blocked_bot":
        return "Bot/access restriction"
    if "timeout" in reason:
        return "Timed out"
    if status == "no_inventory_found":
        return "New inventory not found"
    if status == "no_vehicle_found":
        return "Vehicle detail page not found"
    if status == "no_form_found" or "no selected inquiry form" in reason:
        return "Inquiry form not found"
    if status == "validation_error":
        if "phone" in reason:
            return "Phone field validation"
        if "email" in reason:
            return "Email field validation"
        if "consent" in reason:
            return "Consent validation"
        return "Required field validation"
    if status == "step_ready":
        return "Final submission not verified"
    if status in ("step_unconfirmed", "submitted_unconfirmed"):
        return "No explicit confirmation"
    if "no actionable terminal" in reason or "no actionable" in reason:
        return "Submit control not actionable"
    if "no explicit submission confirmation" in reason:
        return "Submission not confirmed"
    if "intercepts pointer events" in reason:
        return "Page overlay obstructed action"
    stage = {
        "homepage": "Homepage",
        "inventory": "Inventory",
        "vehicle": "Vehicle detail",
        "form": "Form",
        "submit": "Submission",
    }.get(result.stage_reached)
    return f"{stage} stage failed" if stage else "Workflow did not complete"


def format_run_summary(results, *, dry_run, elapsed):
    last_title = "Ready to submit" if dry_run else "Confirmed"
    headings = ("Dealership", "Homepage", "VDP found", "Form found", last_title, "Reason")
    rows = [
        (_report_domain(r.input_url),
         *("Yes" if found else "No" for found in _report_stages(r, dry_run)[:3]),
         _last_stage_text(r, dry_run), _short_reason(r))
        for r in results
    ]
    counts = [sum(_report_stages(r, dry_run)[i] for r in results) for i in range(4)]
    total = len(results)
    rows.append(("TOTAL", *(f"{n}/{total}" for n in counts), ""))
    widths = [max([len(h)] + [len(row[i]) for row in rows]) for i, h in enumerate(headings)]
    border = "+-" + "-+-".join("-" * w for w in widths) + "-+"
    def line(row):
        return "| " + " | ".join(item.ljust(w) for item, w in zip(row, widths)) + " |"
    return "\n".join([
        "DEALERSHIP INQUIRY RESULTS" + (" | DRY RUN" if dry_run else " | AUTHORIZED LIVE RUN"),
        border, line(headings), border,
        *(line(row) for row in rows[:-1]), border, line(rows[-1]), border,
        "Dry-run readiness is not a confirmed submission." if dry_run else
        "Only explicit confirmation is counted as confirmed.",
    ])


def write_run_report(results, report_dir, *, dry_run, elapsed):
    """Save one simple, self-contained HTML results file per finished run."""
    report_dir = Path(report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    path = report_dir / f"results_{now:%Y-%m-%d_%H-%M-%S}_{uuid4().hex[:8]}.html"
    total = len(results)
    labels = ("Homepage", "VDP found", "Form found", "Ready to submit" if dry_run else "Confirmed")
    counts = [sum(_report_stages(r, dry_run)[i] for r in results) for i in range(4)]
    cards = "".join(
        f'<div class="card"><span>{escape(label)}</span><strong>{n}<small>/{total}</small></strong></div>'
        for label, n in zip(labels, counts)
    )
    def cell(value):
        cls = "yes" if value == "Yes" else "no" if value == "No" else "warn"
        return f'<td><span class="pill {cls}">{escape(value)}</span></td>'
    rows = []
    for result in results:
        values = ["Yes" if found else "No" for found in _report_stages(result, dry_run)[:3]]
        values.append(_last_stage_text(result, dry_run))
        rows.append(f'<tr><td>{escape(_report_domain(result.input_url))}</td>'
                    + "".join(cell(v) for v in values)
                    + f'<td class="reason">{escape(_short_reason(result))}</td></tr>')
    headers = "".join(f"<th>{escape(label)}</th>" for label in (*labels, "Reason"))
    mode = "Dry run" if dry_run else "Authorized live run"
    note = ("Ready to submit means the form passed preflight, not that it was submitted."
            if dry_run else "Confirmed means the site returned an explicit confirmation.")
    html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Dealership inquiry results</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#f4f6f9;color:#192438;font:14px system-ui,Segoe UI,sans-serif}}
main{{max-width:1080px;margin:auto;padding:40px 24px}}h1{{font-size:28px;letter-spacing:-.5px;margin:0 0 8px}}
.meta{{color:#64748b;margin:0 0 26px}}.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:24px}}
.card,.panel{{background:#fff;border:1px solid #dfe5ec;border-radius:12px;padding:20px}}
.card span{{color:#52647a;font-size:13px}}.card strong{{display:block;font-size:31px;margin-top:9px}}
.card small{{font-size:19px;color:#8793a1;font-weight:400}}.panel{{padding:0;overflow:auto}}
table{{width:100%;border-collapse:collapse;text-align:left;min-width:820px}}
th,td{{padding:15px 18px;border-bottom:1px solid #e7ebf0;text-align:center;white-space:nowrap}}
th:first-child,td:first-child,th:last-child,td:last-child{{text-align:left}}.reason{{font-size:13px;color:#52647a}}th{{background:#f1f4f8;color:#52647a;font-size:13px}}
tr:last-child td{{border-bottom:none}}.pill{{display:inline-block;border-radius:6px;padding:5px 9px;font-size:12px;font-weight:600}}
.yes{{background:#e4f4e9;color:#17613d}}.no{{background:#f1f3f6;color:#667487}}
.warn{{background:#fff2d5;color:#855900}}.note{{color:#65748b;font-size:13px;margin-top:15px}}
@media print{{body{{background:#fff}}main{{padding:0}}}}
</style></head>
<body><main><h1>Dealership inquiry results</h1>
<p class="meta">{escape(mode)} · {now:%B %d, %Y at %I:%M %p} · {total} dealerships</p>
<div class="cards">{cards}</div>
<div class="panel"><table><thead><tr><th>Dealership</th>{headers}</tr></thead>
<tbody>{"".join(rows)}</tbody></table></div>
<p class="note">{escape(note)}</p>
</main></body></html>"""
    with path.open("x", encoding="utf-8") as f:
        f.write(html)
    return path
