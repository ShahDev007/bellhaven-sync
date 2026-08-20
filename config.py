"""Central configuration for the Bellhaven CRM sync pipeline."""
import os
from pathlib import Path

ROOT = Path(__file__).parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)

STATE_DB = DATA_DIR / "state.sqlite"
LOCATIONS_JSON = DATA_DIR / "locations.json"

SITE_BASE = "https://analyst-assessment-production.up.railway.app"
API_BASE = f"{SITE_BASE}/api/v1"

# Read from the environment so no credential is ever committed. See .env.example.
CRM_TOKEN = os.environ.get("CRM_TOKEN", "")

# The Bellhaven Senior Living (Parent Account) record every owned facility hangs off.
BELLHAVEN_PARENT_ID = "0015QAPLGS3FVYEEEM"

# --- Matching thresholds -----------------------------------------------------
# Scores are additive; see pipeline/match.py for the signal weights.
CONFIDENT_SCORE = 60      # >= this, and unambiguous -> auto-classify as a match
REVIEW_SCORE = 35         # >= this -> surface to a human as a possible match
AMBIGUITY_MARGIN = 15     # runner-up within this many points -> demote to review

# The site and the CRM use different care vocabularies.
CARE_TYPE_MAP = {
    "short-term rehabilitation & nursing": "Skilled Nursing",
    "memory support": "Memory Care",
    "assisted living": "Assisted Living",
    "independent living": "Independent Living",
    "skilled nursing": "Skilled Nursing",
    "memory care": "Memory Care",
}

VALID_STATUSES = ("Active", "Inactive", "Needs Review")
