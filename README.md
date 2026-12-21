# dealer-inquiry

A Python CLI that navigates a dealership homepage, discovers new-vehicle inventory, opens a vehicle detail page (VDP), finds and fills a vehicle inquiry form, and reports the result.

## Important Notice

This project was developed exclusively for a technical assessment and assignment submission. It is intended to demonstrate browser automation, website navigation, form discovery, and validation capabilities.

Evaluators are instructed to use `--dry-run` mode when reviewing the application. This mode evaluates the workflow without deliberately submitting inquiries to dealerships.

Live submission should only be performed with explicit authorization from the relevant website operator.

This project is not intended for commercial lead generation, unsolicited inquiries, spam, or unauthorized automation.

## Setup

Requires Python 3.11.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m playwright install chromium
```

## Environment Variables

Set your own valid email address and phone number before running the application.

```powershell
$env:TEST_EMAIL = "your-email@example.com"
$env:TEST_PHONE = "3125550100"
$env:TEST_ZIP = "60601"
```

Some dealerships enforce email and phone number validation and may reject placeholder or invalid contact information. Use a valid email address and a ten-digit US phone number that you own or are authorized to use.

ZIP defaults to 60601.

## Usage

### Single Dealership

```powershell
python -m dealer_inquiry https://example.com --headed --dry-run --timeout 240
```

### Multiple Dealerships

Create `urls.txt` containing one dealership homepage URL per line.

```powershell
python -m dealer_inquiry --urls-file urls.txt --workers 1 --headed --dry-run --timeout 240 --out runs
```

### Authorized Live Submission

```powershell
python -m dealer_inquiry https://example.com --headed --authorized-submit --timeout 240
```

Replace `https://example.com` with the dealership homepage URL.

Live submissions require explicit authorization. Dry-run mode verifies form readiness without deliberately submitting an inquiry.

## Architecture

| Module | Responsibility |
|---|---|

| `browser.py` | Browser initialization, navigation, cookie handling, popup dismissal, frame handling, screenshots, and network monitoring. |

| `inventory.py` | Discovers and validates new-vehicle inventory pages. |

| `vehicle.py` | Identifies, ranks, opens, and validates individual vehicle detail pages. |

| `form.py` | Discovers inline and modal inquiry forms, identifies CTAs, classifies and fills fields, handles consent controls, and performs validation. |

| `recovery.py` | Bounded recovery when the initial inquiry workflow fails. |

| `submit.py` | Identifies submission controls, provides an Enter-key fallback, prevents duplicate submission attempts, and detects confirmation. |

| `config.py` | Environment variables and run configuration. |

| `cli.py` | Command-line interface and workflow orchestration. |

| `report.py` | Terminal summaries and automatically generated HTML reports. |

| `util.py` | Shared utility functions. |

## Workflow

1. Navigate to the dealership homepage.
2. Discover new-vehicle inventory.
3. Select and validate a vehicle detail page.
4. Discover an inline inquiry form or open one through a relevant CTA.
5. Fill and validate customer information and required consent fields.
6. Identify an actionable submission control.
7. Report submission readiness or perform an authorized submission.
8. Capture confirmation signals and generate results.

## Results

After each run, the application displays a dealership-level summary in the terminal, covering:

- Homepage access
- Vehicle detail page discovery
- Form discovery
- Submission readiness or confirmation

An HTML report is automatically generated in the `reports/` directory and opened in the default browser.

Each run creates a uniquely named report, preserving previous results without overwriting them.

Dry-run readiness does not constitute a confirmed submission.

## Known Limitations

- CAPTCHA and bot restrictions are reported rather than bypassed.
- Custom JavaScript widgets and multi-step inquiry forms may require additional handling.
- Inquiry controls hidden inside secondary menus may not be discovered.
- Phone validation may reject placeholder numbers.
- Restricted iframes and closed shadow roots may prevent interaction.
- Enter-key submission is not supported by every form.


Note: Achieving 100% accuracy across unfamiliar websites remains challenging. A [2016 study by Stony Brook University researchers](https://petsymposium.org/popets/2016/popets-2015-0028.php) evaluated 100,000 websites and discovered approximately 17,000 contact forms, of which 82.5% were successfully submitted.

## Responsible Testing

The application uses the name `Test Lead` and configured test contact information.

Required inquiry consent fields are handled where recognizable, while optional marketing consent is avoided by default. Cookie acceptance is handled separately.

The application is designed to avoid finance, credit, trade-in, login, and other sensitive workflows.

Live submission is limited to one deliberate submission attempt per dealership per run. Ambiguous outcomes are not automatically retried.

Only perform live submissions on authorized dealerships using permitted test contact information.

Keep `.env`, `.venv/`, generated run artifacts, reports, and private logs out of version control.

## Future Improvements

I built this solution entirely using Python and Playwright, as a non-LLM approach was preferred for the assessment.

Introducing a lightweight LLM fallback could significantly improve accuracy on unfamiliar websites. Playwright would continue handling the primary workflow, with the LLM assisting only when deterministic methods fail.

By sending only relevant page elements instead of entire webpages, token usage could remain minimal. The target inference cost would be approximately $5–$10 per 10,000 websites, subject to benchmarking.

Beyond improving accuracy, incorporating AI where it genuinely adds value would also strengthen the product's positioning in stakeholder discussions, client presentations, and marketing efforts!