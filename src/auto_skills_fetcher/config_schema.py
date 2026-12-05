"""Schema of ``config/packs.yaml`` and ``bundles.yaml``.

Every reader validates a config here before using it, so resolvers can rely on the shapes below
and a wrong type is reported as one clear ValueError instead of a TypeError / AttributeError deep
inside resolution. Unknown keys are allowed (forward compatibility); every known key is checked
for type, presence and allowed values. An optional key set to null counts as absent only where
noted (bundle ``skills`` / ``pins`` / ``from_pack`` / ``description`` / ``builtin`` and the
``bundles`` mapping itself); elsewhere null is a wrong type.
"""
from __future__ import annotations

import math
import ntpath
import unicodedata
from pathlib import Path
from typing import Any

import yaml

UPDATE_POLICIES = ("pinned", "track-with-diff", "side-by-side")
SKILL_TEXT_FIELDS = ("slot", "repo", "path", "url", "local_path", "description")
PACK_TEXT_FIELDS = ("description", "domain")
BUNDLE_TEXT_FIELDS = ("description", "from_pack", "builtin")
BUNDLES_STRUCTURE_ERROR = "expected a mapping with a 'bundles' mapping（bundles 設定結構錯誤）"


class ConfigReadError(ValueError, yaml.YAMLError):
    """A config file that exists but cannot be read as YAML. Both a ValueError and a YAMLError,
    so callers catching either keep working."""


def load_yaml_file(path: str | Path) -> Any:
    """The one YAML reader for configs (packs / bundles). Returns the parsed document (None for an
    empty one). A missing file raises FileNotFoundError (callers decide what "missing" means);
    anything else that stops reading it (YAML syntax, absurd nesting -> RecursionError, non-UTF-8,
    other OS errors, ints over the conversion limit) raises ConfigReadError."""
    try:
        with open(path, encoding="utf-8") as fh:
            return yaml.safe_load(fh)
    except FileNotFoundError:
        raise
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as exc:
        if isinstance(exc, RecursionError):
            exc = RecursionError("YAML nested too deeply")
        raise ConfigReadError(f"{path}: cannot read YAML ({exc})") from None


MAX_SKILL_NAME = 128
# Windows device names. ntpath.isreserved (Python 3.13+, on every OS) is the authority; the table
# is the fallback for older Pythons and mirrors it, superscript digits included.
_DEVICE_DIGITS = "123456789\u00b9\u00b2\u00b3"
_WINDOWS_RESERVED = frozenset({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
                               *(f"{dev}{d}" for dev in ("COM", "LPT") for d in _DEVICE_DIGITS)})
_ntpath_isreserved = getattr(ntpath, "isreserved", None)


def _reserved_by_table(name: str) -> bool:
    return name.partition(".")[0].rstrip(" ").upper() in _WINDOWS_RESERVED


def is_windows_reserved(name: str) -> bool:
    """Whether ``name`` is a Windows reserved device name (any case, with or without extension)."""
    if _ntpath_isreserved is not None and _ntpath_isreserved(name):
        return True
    return _reserved_by_table(name)


# Character categories never allowed in a skill name: controls (C0 and C1), format characters
# (bidi overrides, zero-width), surrogates, private use, unassigned, line / paragraph separators.
UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


def safe_skill_dirname(name: Any) -> str:
    """Return ``name`` if it is safe as one directory name inside a skills root, else raise
    ValueError saying why. Skill names come from configs, the registry and remote repos, and
    become ``<root>/<name>/`` when skills are installed natively, so anything that could leave
    the root, hide, or alias another entry is refused: empty; a leading ``.`` (``.``, ``..``,
    hidden directories); ``/``, ``\\`` or ``:`` (drive letters, NTFS streams); any character in
    UNSAFE_CATEGORIES; leading or trailing whitespace; a leading ``~``; a trailing dot; a name
    that Unicode-normalizes (NFC) to something else; Windows device names; over 128 characters.
    Letters, digits, CJK, ``-``, ``_``, inner ``.`` and inner spaces are fine."""
    if not isinstance(name, str) or not name:
        raise ValueError(f"unsafe skill name {_show(name)}: must be a non-empty string")

    def bad(why: str) -> ValueError:
        return ValueError(f"unsafe skill name {name!r}: {why}")

    if name.startswith("."):
        raise bad("starts with '.' (a relative or hidden directory)")
    if any(sep in name for sep in ("/", "\\", ":")):
        raise bad("contains a path separator or drive/stream marker ('/', '\\\\', ':')")
    if any(unicodedata.category(c) in UNSAFE_CATEGORIES for c in name):
        raise bad("contains a control, format, surrogate, private-use, unassigned or line/paragraph separator character")
    if name[0].isspace() or name[-1].isspace():
        raise bad("starts or ends with whitespace")
    if name.startswith("~"):
        raise bad("starts with '~'")
    if name.endswith("."):
        raise bad("ends with a dot")
    if unicodedata.normalize("NFC", name) != name:
        raise bad("is not in Unicode normal form (NFC)")
    if is_windows_reserved(name):
        raise bad("is a reserved device name")
    if len(name) > MAX_SKILL_NAME:
        raise bad(f"is longer than {MAX_SKILL_NAME} characters")
    return name


def type_name(value: Any) -> str:
    """YAML-ish name of a value's type for error messages."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, dict):
        return "mapping"
    if isinstance(value, list):
        return "list"
    return type(value).__name__


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# Numbers are bounded so later float() / arithmetic on them cannot overflow. Ints are compared
# exactly (never converted to float, which raises OverflowError beyond ~1e308).
NUMBER_LIMIT = 10**6


def _is_number(value: Any, low: float = -NUMBER_LIMIT) -> bool:
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return (_is_int(value) or isinstance(value, float)) and low <= value <= NUMBER_LIMIT


def _show(value: Any) -> str:
    """repr for messages; a huge int is not printed (repr of >4300 digits raises ValueError)."""
    if _is_int(value) and not -NUMBER_LIMIT <= value <= NUMBER_LIMIT:
        return "an out-of-range integer"
    try:
        return repr(value)
    except ValueError:  # e.g. a huge int nested in a list
        return f"a {type_name(value)} too large to print"


def _is_name(value: Any) -> bool:
    return isinstance(value, str) and value != ""


def _check_version(where: str, doc: dict) -> None:
    if "version" in doc and not _is_int(doc["version"]):
        raise ValueError(f"{where}: 'version' must be an integer (got {type_name(doc['version'])})")


# ---------------------------------------------------------------------------- packs.yaml


def _check_skill_entry(where: str, index: int, item: Any) -> None:
    at = f"{where}: skill #{index}"
    if not isinstance(item.get("name"), str) or not item["name"]:
        raise ValueError(f"{at}: 'name' must be a non-empty string (got {type_name(item.get('name'))})")
    try:
        safe_skill_dirname(item["name"])  # it becomes a directory name when installed
    except ValueError as exc:
        raise ValueError(f"{at}: {exc}") from None
    for key in SKILL_TEXT_FIELDS:
        if key in item and not isinstance(item[key], str):
            raise ValueError(f"{at} ('{item['name']}'): '{key}' must be a string (got {type_name(item[key])})")


def _check_auto_expand(where: str, cfg: Any) -> None:
    if not isinstance(cfg, dict):
        raise ValueError(f"{where}: 'auto_expand' must be a mapping (got {type_name(cfg)})")
    for key in ("enabled", "allow_replace"):
        if key in cfg and not isinstance(cfg[key], bool):
            raise ValueError(f"{where}: 'auto_expand.{key}' must be true or false (got {type_name(cfg[key])})")
    if "min_score" in cfg and not _is_number(cfg["min_score"]):
        raise ValueError(
            f"{where}: 'auto_expand.min_score' must be a number from -{NUMBER_LIMIT} to {NUMBER_LIMIT}"
            f" (got {_show(cfg['min_score'])})"
        )
    for key in ("max_skills", "max_add_per_run"):
        if key in cfg and not (_is_int(cfg[key]) and _is_number(cfg[key], 0)):
            raise ValueError(
                f"{where}: 'auto_expand.{key}' must be an integer from 0 to {NUMBER_LIMIT} (got {_show(cfg[key])})"
            )


def _check_pack(name: str, pack: Any, packs: dict) -> None:
    where = f"packs config: pack '{name}'"
    if not isinstance(pack, dict):
        raise ValueError(f"{where} must be a mapping (got {type_name(pack)})")
    for key in PACK_TEXT_FIELDS:
        if key in pack and not isinstance(pack[key], str):
            raise ValueError(f"{where}: '{key}' must be a string (got {type_name(pack[key])})")
    if "update_policy" in pack and pack["update_policy"] not in UPDATE_POLICIES:
        raise ValueError(
            f"{where}: 'update_policy' must be one of {', '.join(UPDATE_POLICIES)} (got {_show(pack['update_policy'])})"
        )
    if "hysteresis_margin" in pack and not _is_number(pack["hysteresis_margin"]):
        raise ValueError(
            f"{where}: 'hysteresis_margin' must be a number from -{NUMBER_LIMIT} to {NUMBER_LIMIT}"
            f" (got {_show(pack['hysteresis_margin'])})"
        )
    if "auto_expand" in pack:
        _check_auto_expand(where, pack["auto_expand"])
    extends = pack.get("extends", [])
    if not isinstance(extends, list):
        raise ValueError(f"{where}: 'extends' must be a list (got {type_name(extends)})")
    for parent in extends:
        if not isinstance(parent, str):
            raise ValueError(f"{where}: 'extends' must be a list of pack names (got {type_name(parent)})")
        if parent not in packs:
            raise ValueError(f"{where}: 'extends' names unknown pack '{parent}'")
    skills = pack.get("skills", [])
    if not isinstance(skills, list):
        raise ValueError(f"{where}: 'skills' must be a list (got {type_name(skills)})")
    for index, item in enumerate(skills, 1):
        if not isinstance(item, dict):
            raise ValueError(f"{where}: skill entries must be mappings (skill #{index} is {type_name(item)})")
        _check_skill_entry(where, index, item)


def validate_packs_config(cfg: Any) -> None:
    """Raise ValueError unless ``cfg`` is a valid packs config (see the module docstring)."""
    if not isinstance(cfg, dict):
        raise ValueError(f"packs config must be a mapping (got {type_name(cfg)})")
    _check_version("packs config", cfg)
    packs = cfg.get("packs", {})
    if not isinstance(packs, dict):
        raise ValueError(f"packs config: 'packs' must be a mapping (got {type_name(packs)})")
    for name, pack in packs.items():
        if not _is_name(name):
            raise ValueError(f"packs config: pack names must be non-empty strings (got {_show(name)})")
        _check_pack(name, pack, packs)


# ---------------------------------------------------------------------------- bundles.yaml


def validate_bundles_doc(doc: Any) -> dict:
    """Validate the top level of a bundles config; returns its ``bundles`` mapping (null -> {})."""
    if not isinstance(doc, dict):
        raise ValueError(f"{BUNDLES_STRUCTURE_ERROR} (got {type_name(doc)})")
    bundles = doc.get("bundles")
    if bundles is None:
        bundles = {}
    if not isinstance(bundles, dict):
        raise ValueError(f"{BUNDLES_STRUCTURE_ERROR} ('bundles' is {type_name(bundles)})")
    _check_version("bundles config", doc)
    for name in bundles:
        if not _is_name(name):
            raise ValueError(f"bundles config: bundle names must be non-empty strings (got {_show(name)})")
    return bundles


def _check_bundle_skill(where: str, index: int, entry: Any) -> None:
    name = entry if _is_name(entry) else entry.get("name") if isinstance(entry, dict) else None
    if _is_name(name):  # skill names become directory names when installed natively
        try:
            safe_skill_dirname(name)
        except ValueError as exc:
            raise ValueError(f"{where}: skill #{index}: {exc}") from None
    if _is_name(entry):
        return
    if isinstance(entry, dict):
        keys = [k for k in ("name", "id") if k in entry]
        if keys and all(_is_name(entry[k]) for k in keys):
            return
    raise ValueError(
        f"{where}: skill #{index} must be a skill name or a mapping with a 'name' / 'id' string"
        f" (got {_show(entry)})"
    )


def validate_bundle(name: str, bundle: Any) -> None:
    """Raise ValueError unless ``bundle`` is a valid bundle entry."""
    where = f"invalid bundle '{name}'"
    if not isinstance(bundle, dict):
        raise ValueError(f"{where}: entry must be a mapping (got {type_name(bundle)})")
    for key in BUNDLE_TEXT_FIELDS:
        value = bundle.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{where}: '{key}' must be a string (got {type_name(value)})")
    skills = bundle.get("skills")
    if skills is not None:
        if not isinstance(skills, list):
            raise ValueError(f"{where}: 'skills' must be a list (got {type_name(skills)})")
        for index, entry in enumerate(skills, 1):
            _check_bundle_skill(where, index, entry)
    pins = bundle.get("pins")
    if pins is not None:
        if not isinstance(pins, dict):
            raise ValueError(f"{where}: 'pins' must be a mapping (got {type_name(pins)})")
        for skill, tree_hash in pins.items():
            if not _is_name(skill) or not (tree_hash is None or isinstance(tree_hash, str)):
                raise ValueError(
                    f"{where}: 'pins' must map skill names to tree hashes (got {_show(skill)}: {_show(tree_hash)})"
                )


def validate_bundles_config(doc: Any) -> dict:
    """Validate a whole bundles config (top level and every bundle); returns its bundles."""
    bundles = validate_bundles_doc(doc)
    for name, bundle in bundles.items():
        validate_bundle(name, bundle)
    return bundles
