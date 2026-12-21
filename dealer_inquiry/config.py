from dataclasses import dataclass
import os
from pathlib import Path
from typing import Optional


TEST_MESSAGE = (
    "Automated test inquiry for a technical evaluation. "
    "Please disregard; no reply needed."
)


@dataclass(frozen=True)
class Identity:
    first_name: str = "Test"
    last_name: str = "Lead"
    full_name: str = "Test Lead"
    email: str = ""
    phone: str = ""
    zip: str = "60601"
    allow_marketing_consent: bool = False


def load_identity() -> Identity:
    env_path = Path(".env")
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip("\"").strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
    email = os.getenv("TEST_EMAIL", "").strip()
    phone = "".join(c for c in os.getenv("TEST_PHONE", "").strip() if c.isdigit())
    zip_code = os.getenv("TEST_ZIP", "60601").strip() or "60601"
    return Identity(email=email, phone=phone, zip=zip_code,
                    allow_marketing_consent=os.getenv("TEST_ALLOW_MARKETING_CONSENT", "0") == "1")


def validate_identity(identity: Identity) -> Optional[str]:
    if not identity.email:
        return "TEST_EMAIL is required"
    if not identity.phone:
        return "TEST_PHONE is required"
    if len(identity.phone) != 10:
        return "TEST_PHONE must contain exactly 10 digits"
    return None


@dataclass(frozen=True)
class RunConfig:
    timeout_s: float = 150.0
    navigation_timeout_ms: int = 30000
    load_timeout_ms: int = 8000
    headed: bool = False
    dry_run: bool = False
    output_dir: Path = Path("runs")
