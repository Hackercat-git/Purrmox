"""Settings that can be edited in the browser, kept in their own file next to the data.

Only harmless sections can be changed this way. Logins, tokens, actions, widgets and the host helper stay in the
main configuration file, which the service cannot write.
"""
import copy
import os
import re

import yaml

EDITABLE = ("apps", "links", "services", "cert_checks", "family", "media", "alerts")
SECRET = re.compile(r"token|secret|password|passwd|hash|key|webhook", re.I)
LIMIT = 64 * 1024


def _need(ok, message):
    if not ok:
        raise ValueError(message)


def _entries(value, name, required):
    _need(isinstance(value, list), f"{name} must be a list")
    for item in value:
        _need(isinstance(item, dict) and all(isinstance(item.get(k), str) and item[k] for k in required),
              f"every entry of {name} needs: {', '.join(required)}")


def parse(text):
    """Check edited YAML and return it as a dictionary; raises ValueError with a readable reason."""
    _need(len(text) <= LIMIT, "too large")
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"not valid YAML: {str(e).splitlines()[0]}") from None
    _need(isinstance(data, dict), "expected sections such as apps: or links:")
    extra = [str(k) for k in data if k not in EDITABLE]
    _need(not extra, f"cannot be edited here: {', '.join(extra)}")
    if "apps" in data:
        _entries(data["apps"], "apps", ("group",))
        for group in data["apps"]:
            _entries(group.get("items"), "apps items", ("name",))
    if "links" in data:
        _entries(data["links"], "links", ("url",))
    for key in ("services", "cert_checks"):
        if key in data:
            _need(isinstance(data[key], list) and all(isinstance(i, (dict, str)) for i in data[key]),
                  f"{key} must be a list")
    for key in ("family", "media", "alerts"):
        if key in data:
            _need(isinstance(data[key], dict), f"{key} must be a section")
    for k, v in (data.get("alerts") or {}).items():
        _need(isinstance(v, (int, float, str, bool)), f"alerts.{k} must be a single value")
    media = data.get("media") or {}
    _need(isinstance(media.get("unwatched_days", 1), int), "media.unwatched_days must be a number")
    _need(isinstance(media.get("subtitle_languages", []), list), "media.subtitle_languages must be a list")
    for k, v in (data.get("family") or {}).items():
        _need(isinstance(v, list), f"family.{k} must be a list")
    return data


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def apply(cfg, path):
    """The configuration with the edited sections laid over it. A broken file is reported and ignored."""
    text = read(path)
    if text is None:
        return cfg
    try:
        return {**cfg, **parse(text)}
    except ValueError as e:
        print(f"Ignoring {path}: {e}")
        return cfg


def current_text(cfg):
    shown = {k: copy.deepcopy(cfg[k]) for k in EDITABLE if k in cfg}
    return yaml.safe_dump(shown, allow_unicode=True, sort_keys=False)


def write(path, text):
    """Save (or with ``None`` switch off) the edited settings; the previous version is kept as ``.bak``."""
    if text is not None:
        parse(text)
    if os.path.exists(path):
        os.replace(path, path + ".bak")
    if text is not None:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)


def redact(value, key=""):
    """A copy of the configuration that is safe to put in a downloaded backup."""
    if SECRET.search(str(key)) and not str(key).endswith("_env") and not isinstance(value, (dict, list)):
        return "***"
    if isinstance(value, dict):
        return {k: redact(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, key) for v in value]
    if isinstance(value, str):
        return re.sub(r"(://)[^/@\s]+@", r"\1***@", value)
    return value
