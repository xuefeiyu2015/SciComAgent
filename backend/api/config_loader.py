"""Config-driven model factory.

Single place that turns a ROLE (extractor / drafter / reviewer / researcher)
into a ready-to-call chat model. Concrete provider/model names are read from
config (config/config.yaml) with an environment fallback — NEVER hardcoded
(see CLAUDE.md: declare models by role, read names from config).

The model layer is LangChain's ``init_chat_model``; API keys are read from
the environment by the underlying provider client (byo_key), never stored.
A repo-root ``.env`` is auto-loaded on import (an exported shell var wins),
so dropping a key into ``.env`` is enough — no manual ``export`` needed.

Resolution per role/field (provider, model):
    - missing / empty / the literal "env"  -> default env var for that
      role+field, e.g. EXTRACTOR_PROVIDER / EXTRACTOR_MODEL
    - "env:SOME_VAR"                        -> that specific env var
    - any other string                      -> used as a literal value
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv
from langchain.chat_models import init_chat_model

# Roles this agent declares (mirror agent.yaml model_requirements).
# "researcher", "stylist" and "image_reviewer" are optional at runtime:
# topic/background/style and api.lettering call them with
# fallback="extractor", so leaving them unconfigured never breaks a run.
ROLES = ("extractor", "drafter", "reviewer", "researcher", "stylist", "image_reviewer")

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CONFIG_PATH = _REPO_ROOT / "config" / "config.yaml"
_ENV_PATH = _REPO_ROOT / ".env"

# Auto-load the repo .env once at import. override=False: an already-exported
# shell var wins; .env only fills gaps. Missing .env is a harmless no-op.
load_dotenv(_ENV_PATH)


# Settings stored in the database (app_settings), laid over the YAML. The
# hosted app keeps its model and search choices there, because Railway's disk
# — and so config/config.yaml — is wiped on every redeploy.
_OVERLAY: dict[str, Any] = {}


def _merge(base: dict[str, Any], top: dict[str, Any]) -> dict[str, Any]:
    """`top` laid over `base`, recursively for nested mappings."""
    merged = dict(base)
    for key, value in top.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def read_yaml(path: Path) -> dict[str, Any]:
    """One YAML config file, or {} when it does not exist."""
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


@lru_cache(maxsize=1)
def _load_config() -> dict[str, Any]:
    """config/config.yaml with the database overlay on top. Missing file -> overlay only."""
    return _merge(read_yaml(_CONFIG_PATH), _OVERLAY)


def set_overlay(values: dict[str, Any]) -> None:
    """Replace the database settings laid over the YAML, and drop the cache."""
    global _OVERLAY
    _OVERLAY = dict(values or {})
    _load_config.cache_clear()


def overlay() -> dict[str, Any]:
    return dict(_OVERLAY)


def reload_config() -> None:
    """Forget the cached config so the next read sees the file on disk.

    Needed because `_load_config` is memoized for the life of the process:
    without this, saving models from the settings sidebar would not take effect
    until a restart. Call it after any write to `config/config.yaml`.
    """
    _load_config.cache_clear()


def config_path() -> Path:
    """The config file this process reads. One source of truth for writers."""
    return _CONFIG_PATH


def env_path() -> Path:
    """The `.env` file auto-loaded on import; where key writes must land."""
    return _ENV_PATH


def _resolve(value: Any, default_env: str) -> str | None:
    """Resolve a config value to a concrete string.

    "env" -> os.environ[default_env]; "env:VAR" -> os.environ[VAR];
    empty/None -> default_env; anything else is a literal.
    """
    if value is None or value == "" or value == "env":
        return os.environ.get(default_env)
    if isinstance(value, str) and value.startswith("env:"):
        return os.environ.get(value[len("env:") :])
    return str(value)


def resolve_role(role: str) -> tuple[str, str]:
    """Return (provider, model) for a role, raising if either is unresolved."""
    if role not in ROLES:
        raise ValueError(f"unknown model role {role!r}; expected one of {ROLES}")

    spec = _load_config().get("models", {}).get(role, {}) or {}
    provider = _resolve(spec.get("provider"), f"{role.upper()}_PROVIDER")
    model = _resolve(spec.get("model"), f"{role.upper()}_MODEL")

    missing = [n for n, v in (("provider", provider), ("model", model)) if not v]
    if missing:
        raise ValueError(
            f"model role {role!r}: missing {', '.join(missing)}. "
            f"Set it in {_CONFIG_PATH} or via {role.upper()}_PROVIDER / "
            f"{role.upper()}_MODEL."
        )
    return provider, model


def _env_number(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def get_model(
    role: str,
    temperature: float = 0.0,
    fallback: str | None = None,
    timeout: float | None = None,
    max_retries: int | None = None,
):
    """Build the chat model for a role.

    Args:
        role: one of ROLES.
        temperature: sampling temperature passed to the provider.
        fallback: optional role to resolve instead when `role` is declared
            but unconfigured (e.g. researcher -> extractor). An unknown
            `role` still raises — the fallback never masks a typo.
        timeout / max_retries: per-call bounds. Default to MODEL_TIMEOUT_SECONDS
            (120) and MODEL_MAX_RETRIES (2): the provider clients' own defaults
            (no timeout, ~6 retries with backoff) turn a quota or unknown-model
            error into minutes of silence.

    Returns:
        A LangChain chat model. API keys are read from the environment by
        the provider client (byo_key); none are stored in config.
    """
    served_by = role
    try:
        provider, model = resolve_role(role)
    except ValueError:
        if fallback is None or role not in ROLES:
            raise
        provider, model = resolve_role(fallback)
        served_by = fallback
    chat = init_chat_model(
        model,
        model_provider=provider,
        temperature=temperature,
        timeout=timeout if timeout is not None else _env_number("MODEL_TIMEOUT_SECONDS", 120),
        max_retries=max_retries if max_retries is not None else int(_env_number("MODEL_MAX_RETRIES", 2)),
    )
    # Imported here, not at module top: api.telemetry imports this module.
    from api import telemetry

    # The ROLE rides on every call as a tag + metadata, so the dashboard can
    # group tokens / latency / cost per subagent. `served_by` says which role's
    # config actually answered (differs only when the fallback was used).
    # Call sites only `.invoke`, which a RunnableBinding supports unchanged.
    return chat.with_config(
        callbacks=telemetry.callbacks(role),
        run_name=role,
        tags=[f"role:{role}"],
        metadata={"role": role, "served_by": served_by, "model": model},
    )


def capabilities() -> dict[str, Any]:
    """Report agent readiness: configured model roles + enabled search sources.

    Booleans only — never returns key values (byo_key). Backs the `health` MCP
    tool and the `/health` probe declared in agent.yaml.

    Returns a dict:
        roles           {role: bool}  — whether each role resolves to a model
                        (researcher False is fine; it falls back to extractor)
        search_sources  list[str]     — enabled external search clients
        optional_keys   {name: bool}  — presence of optional API keys (never values)
        byo_key         True          — keys are brought via env, never stored
        card_font       bool          — a font claim cards can be drawn with
                        exists; False means every card will refuse (#44)
    """
    # Imported here to avoid an import cycle (api.sources imports this module).
    from api.sources import enabled_sources

    roles: dict[str, bool] = {}
    for role in ROLES:
        try:
            resolve_role(role)
            roles[role] = True
        except ValueError:
            roles[role] = False

    return {
        "roles": roles,
        "search_sources": enabled_sources(),
        "optional_keys": {
            "tavily": bool(os.environ.get("TAVILY_API_KEY")),
            "semantic_scholar": bool(os.environ.get("S2_API_KEY")),
            "ncbi": bool(os.environ.get("NCBI_API_KEY")),
        },
        "byo_key": True,
        "card_font": _card_font_available(),
    }


def _card_font_available() -> bool:
    """Whether a font exists that claim cards can actually be drawn with.

    Images are useless without one: `render_claim_card` refuses rather than
    draw tofu boxes, so on an image with no CJK-capable font installed EVERY
    card refuses (#44). That failure used to surface only mid-run, as missing
    assets and an `image_error` notice; reporting it here means `health` says
    so before anything is generated.

    Imported inside the function because `api.claimcard` imports this module
    for `resolve_setting` — the same cycle-avoidance `enabled_sources` uses.
    """
    try:
        from api.claimcard import resolve_font_path

        resolve_font_path()
        return True
    except Exception:
        # Any failure to produce a usable font path is a False here, never an
        # exception: `health` must stay answerable on a broken deployment,
        # since diagnosing one is exactly what it is for.
        return False


def resolve_setting(
    path: tuple[str, ...], default_env: str, default: str = ""
) -> str:
    """Resolve a non-model setting from config with env indirection.

    Walks `path` into config/config.yaml (e.g. ("search", "sources")) and
    resolves the leaf with the same semantics as model fields: "env" / empty /
    missing -> `default_env`, "env:VAR" -> that var, else literal. A YAML list
    leaf is joined into a comma-separated string. Falls back to `default`
    when nothing resolves — settings are optional, so this never raises.
    """
    node: Any = _load_config()
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
    if isinstance(node, list):
        node = ",".join(str(item) for item in node)
    elif isinstance(node, dict):  # a mapping is not a leaf value
        node = None
    resolved = _resolve(node, default_env)
    return resolved if resolved else default
