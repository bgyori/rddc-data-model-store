"""Settings, read from environment variables."""

import os
from pathlib import Path

# The directory of local files when DMS_HOME is not set
DEFAULT_HOME = Path.home() / ".data" / "rddc_dms"

# The RDDC standards registry at a fixed rddc-model commit
REGISTRY_URL = (
    "https://raw.githubusercontent.com/Sage-Bionetworks/rddc-model/"
    "846c636871dfa91140a854298fdb46a3805cedbb/"
    "src/data/standards_registry.yaml"
)


def home() -> Path:
    """Return the directory of local files, DMS_HOME or DEFAULT_HOME."""
    return Path(os.environ.get("DMS_HOME", DEFAULT_HOME))


def get(name: str) -> str | None:
    """Return a setting from the environment, or its default."""
    defaults = {
        # A local directory or an s3://bucket/prefix URL
        "DMS_STORE": str(home() / "store"),
        # The ID of the Cirro project whose sheets hold the loaded snapshots
        "DMS_CIRRO_PROJECT": None,
        # An OAuth app to sign in to Cirro as, without a prompt
        "CIRRO_CLIENT_ID": None,
        "CIRRO_CLIENT_SECRET": None,
        # A URL or local path of the standards registry
        "DMS_REGISTRY": REGISTRY_URL,
        "UMLS_API_KEY": None,
    }
    return os.environ.get(name, defaults[name])
