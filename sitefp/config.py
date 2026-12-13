"""All tunable parameters live here. Changing any value under "fingerprint
shape" changes the features produced, so rescan (--rescan) after editing them.
"""
import json
from dataclasses import asdict, dataclass, fields

SCHEMA_VERSION = 2                     # 2: language, comment and string features


@dataclass(frozen=True)
class Config:
    # --- input limits (protect the scan from pathological sites) ---
    max_file_bytes: int = 3_000_000    # bytes read per file; the rest is ignored
    max_files_per_site: int = 2000     # shallowest files are kept first
    max_dom_nodes: int = 200_000       # elements examined per page
    site_timeout_s: int = 120          # wall-clock limit per site
    # --- fingerprint shape ---
    max_name_len: int = 80             # longer class/id names are dropped
    max_value_len: int = 120           # readable sample stored per feature
    min_subtree_nodes: int = 8         # smallest DOM subtree worth hashing
    collapse_repeats: bool = True      # treat <li><li><li> like a single <li>
    path_len: int = 4                  # tags per tag-path shingle
    js_kgram: int = 20                 # tokens per JS snippet fingerprint
    js_window: int = 12                # winnowing window (match guaranteed at
    #                                    js_kgram + js_window - 1 shared tokens)
    min_block_chars: int = 50          # smallest inline/external block to hash
    min_css_rule_chars: int = 30       # smallest CSS rule to hash
    text_kgram: int = 5                # words per visible-text shingle
    text_window: int = 4               # winnowing window for text (match guaranteed at
    #                                    text_kgram + text_window - 1 shared words)
    min_word_len: int = 3              # shorter words are not recorded as `word`
    max_word_len: int = 40             # longer "words" (tokens, hashes) are dropped
    min_comment_chars: int = 8         # shorter comments are ignored
    min_jsstr_chars: int = 8           # shorter JS string literals are ignored
    sample_per_file: int = 2000        # cap per file for sampled feature types
    max_per_type: int = 20_000         # cap per site for each feature type
    # --- scan mechanics ---
    batch_sites: int = 200             # sites written to the database at once

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


def load_config(path=None) -> Config:
    """Defaults, optionally overridden by a JSON file of {name: value}."""
    if not path:
        return Config()
    with open(path, encoding="utf-8") as f:
        overrides = json.load(f)
    known = {f.name for f in fields(Config)}
    unknown = set(overrides) - known
    if unknown:
        raise ValueError(f"unknown config keys: {sorted(unknown)}")
    return Config(**overrides)


# Identifiers that directly link sites. name -> regex; group 1 (or the whole
# match) becomes the feature value "name:match".
IDENT_PATTERNS = {
    "ga": r"\bUA-\d{4,10}-\d{1,4}\b",
    "ga4": r"\bG-[A-Z0-9]{8,12}\b",
    "gtm": r"\bGTM-[A-Z0-9]{4,9}\b",
    "adsense": r"\bca-pub-\d{10,20}\b",
    "gads": r"\bAW-\d{6,12}\b",
    "fbpixel": r"fbq\(\s*['\"]init['\"]\s*,\s*['\"](\d{8,20})['\"]",
    "yandex": r"\bym\(\s*(\d{6,10})\s*,",
    # contact handles and payout destinations
    "tg_bot": r"\b(\d{8,10}:[A-Za-z0-9_-]{35})\b",
    "tg_chat": r"chat_?id[\"'\s]*[:=]\s*[\"']?(-?\d{5,16})",
    "tg_user": r"\bt(?:elegram)?\.me/([A-Za-z0-9_]{5,32})\b",
    "whatsapp": r"\bwa\.me/(\d{7,15})\b",
    "discord": r"discord(?:app)?\.com/api/webhooks/(\d{15,22}/[\w-]{20,100})",
    "btc": r"\b(bc1[ac-hj-np-z02-9]{25,87})\b",
    "eth": r"\b(0x[a-fA-F0-9]{40})\b",
    # third-party keys and site IDs
    "google_api": r"\bAIza[0-9A-Za-z_-]{35}\b",
    "recaptcha": r"\b6L[0-9A-Za-z_-]{38}\b",
    "stripe": r"\bpk_live_[0-9A-Za-z]{24,99}\b",
    "hotjar": r"\bhjid\s*:\s*(\d{5,10})",
    "clarity": r"clarity[\"']\s*,\s*[\"']script[\"']\s*,\s*[\"']([a-z0-9]{8,12})[\"']",
    "email": r"\b[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,3}\.[A-Za-z]{2,24}\b",
}
# "logo@2x.png" looks like an email address; drop matches ending in these.
EMAIL_FALSE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js", ".ico")
