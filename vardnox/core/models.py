"""Ordered model candidates, provider references and per-call selection.

A home without a [models] table keeps the original single-interface Codex
behaviour. When [models] is present, Vardnox chooses an ordered candidate for
each invocation and the Codex adapter loads only that candidate's provider and
model overrides for the call. Secrets stay in environment variables; config,
task records, command lines and logs only carry references (names).
"""

from dataclasses import dataclass
import hashlib
import json
import os
import re
from urllib.parse import urlsplit

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_DATA_CLASSES = ("personal", "public")
_PERMISSIONS = ("auto", "paid")
_CANDIDATE_KEYS = {
    "alias", "provider", "model", "credential", "enabled", "permission",
    "data_classes", "limit_pool", "fee_info",
    "pricing", "unit_price", "currency",
}
_PROVIDER_KEYS = {"base_url", "wire_api", "env_key"}
_MODELS_KEYS = {
    "candidates", "task_timeout_seconds", "rate_limit_cooldown_seconds",
    "approval_timeout_seconds",
}


class ModelConfigError(ValueError):
    """Safe configuration error: never includes secret values."""


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    wire_api: str = "responses"
    env_key: str | None = None

    def fingerprint(self) -> str:
        return _digest({"name": self.name, "base_url": self.base_url,
                        "wire_api": self.wire_api, "env_key": self.env_key})


@dataclass(frozen=True)
class Candidate:
    alias: str
    provider: str
    model: str
    credential: str
    enabled: bool = True
    permission: str = "paid"
    data_classes: tuple[str, ...] = ("personal", "public")
    limit_pool: str = ""
    fee_info: str = ""
    position: int = 0
    legacy: bool = False
    provider_config: Provider | None = None
    credential_present: bool = True
    pricing: str = "unknown"
    unit_price: int = 0
    currency: str = "USD"

    @property
    def pool_key(self) -> str:
        if self.limit_pool:
            return self.limit_pool
        if self.legacy:
            return "legacy"
        return f"{self.provider}:{self.credential}"

    def fingerprint(self) -> str:
        provider = self.provider_config.fingerprint() if self.provider_config else None
        return _digest({
            "alias": self.alias, "provider": self.provider, "model": self.model,
            "credential": self.credential, "permission": self.permission,
            "data_classes": list(self.data_classes), "limit_pool": self.pool_key,
            "fee_info": self.fee_info, "provider_config": provider, "legacy": self.legacy,
            "pricing": self.pricing, "unit_price": self.unit_price,
            "currency": self.currency,
        })

    def allows(self, data_class: str) -> bool:
        return data_class in self.data_classes


@dataclass(frozen=True)
class ModelCatalog:
    candidates: tuple[Candidate, ...]
    legacy: bool
    task_timeout_seconds: int | None = None
    rate_limit_cooldown_seconds: int = 60
    approval_timeout_seconds: int = 600

    def by_alias(self, alias: str) -> Candidate | None:
        for candidate in self.candidates:
            if candidate.alias == alias:
                return candidate
        return None

    def auto_candidates(self, data_class: str) -> list[Candidate]:
        return [c for c in self.candidates if c.enabled and c.permission == "auto"
                and c.allows(data_class) and c.credential_present]

    def paid_candidates(self, data_class: str) -> list[Candidate]:
        return [c for c in self.candidates if c.enabled and c.permission == "paid"
                and c.allows(data_class) and c.credential_present]

    def usable(self, data_class: str) -> list[Candidate]:
        # Paid fallbacks always come after every automatic candidate.
        return self.auto_candidates(data_class) + self.paid_candidates(data_class)


def _digest(value) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _positive_int(spec: dict, key: str, default: int, low: int, high: int) -> int:
    value = spec.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise ModelConfigError(f"models.{key} must be an integer from {low} to {high}")
    return value


def _parse_provider(name: str, spec: object) -> Provider:
    if not _ALIAS.fullmatch(name):
        raise ModelConfigError(f"Invalid provider name: {name}")
    if not isinstance(spec, dict) or spec.keys() - _PROVIDER_KEYS:
        raise ModelConfigError(f"provider.{name} must be a table with base_url and optional wire_api")
    base_url = spec.get("base_url")
    if not isinstance(base_url, str) or not base_url.strip():
        raise ModelConfigError(f"provider.{name}.base_url is required")
    parsed = urlsplit(base_url.strip())
    if parsed.scheme not in ("https", "http") or not parsed.netloc or parsed.username or parsed.password:
        raise ModelConfigError(f"provider.{name}.base_url must be an http(s) URL without credentials")
    if parsed.fragment:
        raise ModelConfigError(f"provider.{name}.base_url must not contain a fragment")
    wire_api = spec.get("wire_api", "responses")
    if not isinstance(wire_api, str) or wire_api not in ("responses", "chat"):
        raise ModelConfigError(f"provider.{name}.wire_api must be 'responses' or 'chat'")
    env_key = spec.get("env_key")
    if env_key is not None and (not isinstance(env_key, str) or not _ENV_NAME.fullmatch(env_key)):
        raise ModelConfigError(f"provider.{name}.env_key must be an environment variable name")
    return Provider(name=name, base_url=base_url.strip(), wire_api=wire_api, env_key=env_key)


def load_models_config(config: dict, env: dict | None = None) -> ModelCatalog:
    """Validate [models]/[providers]. Missing env credentials mark a candidate unusable."""
    env = os.environ if env is None else env
    if "models" not in config:
        legacy = Candidate(alias="default", provider="", model="", credential="",
                           permission="auto", data_classes=_DATA_CLASSES, legacy=True)
        return ModelCatalog(candidates=(legacy,), legacy=True)
    spec = config.get("models")
    if not isinstance(spec, dict):
        raise ModelConfigError("Expected [models] table")
    unknown = spec.keys() - _MODELS_KEYS
    if unknown:
        raise ModelConfigError(f"Unsupported [models] keys: {', '.join(sorted(unknown))}")
    task_timeout = spec.get("task_timeout_seconds")
    if task_timeout is not None:
        task_timeout = _positive_int(spec, "task_timeout_seconds", 120, 1, 3600)
    rate_cooldown = _positive_int(spec, "rate_limit_cooldown_seconds", 60, 1, 86400)
    approval_timeout = _positive_int(spec, "approval_timeout_seconds", 600, 1, 86400)

    raw_candidates = spec.get("candidates")
    if not isinstance(raw_candidates, list) or not raw_candidates:
        raise ModelConfigError("models.candidates must be a non-empty list")
    raw_providers = config.get("providers", {})
    if not isinstance(raw_providers, dict):
        raise ModelConfigError("Expected [providers] table")
    providers = {name: _parse_provider(name, item) for name, item in raw_providers.items()}

    seen = set()
    candidates = []
    for index, item in enumerate(raw_candidates):
        if not isinstance(item, dict):
            raise ModelConfigError("Each models.candidates entry must be a table")
        unknown = item.keys() - _CANDIDATE_KEYS
        if unknown:
            raise ModelConfigError(
                f"Unsupported candidate keys: {', '.join(sorted(unknown))}")
        alias = item.get("alias")
        if not isinstance(alias, str) or not _ALIAS.fullmatch(alias):
            raise ModelConfigError("candidate.alias must be a short identifier")
        if alias in seen:
            raise ModelConfigError(f"Duplicate candidate alias: {alias}")
        seen.add(alias)
        provider_name = item.get("provider")
        if not isinstance(provider_name, str) or provider_name not in providers:
            raise ModelConfigError(f"Candidate {alias} references an unknown provider")
        model = item.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ModelConfigError(f"Candidate {alias} requires a model")
        credential = item.get("credential")
        if not isinstance(credential, str) or not _ENV_NAME.fullmatch(credential):
            raise ModelConfigError(f"Candidate {alias} credential must be an environment variable name")
        enabled = item.get("enabled", True)
        if type(enabled) is not bool:
            raise ModelConfigError(f"Candidate {alias} enabled must be true or false")
        # An undeclared permission is never auto-called; it behaves as paid
        # and therefore requires explicit approval before any invocation.
        permission = item.get("permission", "paid")
        if permission not in _PERMISSIONS:
            raise ModelConfigError(f"Candidate {alias} permission must be 'auto' or 'paid'")
        data_classes = item.get("data_classes", list(_DATA_CLASSES))
        if (not isinstance(data_classes, list) or not data_classes
                or any(value not in _DATA_CLASSES for value in data_classes)
                or len(data_classes) != len(set(data_classes))):
            raise ModelConfigError(f"Candidate {alias} data_classes must be a non-empty unique list")
        limit_pool = item.get("limit_pool", "")
        if not isinstance(limit_pool, str) or (limit_pool and not _ALIAS.fullmatch(limit_pool)):
            raise ModelConfigError(f"Candidate {alias} limit_pool must be a short identifier")
        fee_info = item.get("fee_info", "")
        if not isinstance(fee_info, str) or len(fee_info) > 200:
            raise ModelConfigError(f"Candidate {alias} fee_info must be a short string")
        pricing = item.get("pricing", "unknown")
        if pricing not in ("free", "paid", "unknown"):
            raise ModelConfigError(f"Candidate {alias} pricing must be 'free', 'paid' or 'unknown'")
        unit_price = item.get("unit_price", 0)
        if type(unit_price) is not int or unit_price < 0:
            raise ModelConfigError(f"Candidate {alias} unit_price must be a nonnegative integer")
        currency = item.get("currency", "USD")
        if not isinstance(currency, str) or not currency or len(currency) > 16:
            raise ModelConfigError(f"Candidate {alias} currency must be a short string")
        provider = providers[provider_name]
        present = bool(env.get(credential))
        candidates.append(Candidate(
            alias=alias, provider=provider_name, model=model.strip(), credential=credential,
            enabled=enabled, permission=permission, data_classes=tuple(data_classes),
            limit_pool=limit_pool, fee_info=fee_info, position=index, legacy=False,
            provider_config=provider, credential_present=present,
            pricing=pricing, unit_price=unit_price, currency=currency,
        ))
    if not any(c.enabled for c in candidates):
        raise ModelConfigError("No enabled model candidates are configured")
    return ModelCatalog(candidates=tuple(candidates), legacy=False,
                        task_timeout_seconds=task_timeout,
                        rate_limit_cooldown_seconds=rate_cooldown,
                        approval_timeout_seconds=approval_timeout)


def check_models(catalog: ModelCatalog, data_class: str = "personal") -> dict:
    """Offline summary for CLI checks. Never returns secret values."""
    items = []
    for candidate in catalog.candidates:
        if candidate.legacy:
            status = "legacy"
        elif not candidate.enabled:
            status = "disabled"
        elif not candidate.credential_present:
            status = "missing_credential"
        elif not candidate.allows(data_class):
            status = "data_class_not_allowed"
        else:
            status = "ok"
        items.append({
            "alias": candidate.alias, "provider": candidate.provider, "model": candidate.model,
            "permission": candidate.permission, "enabled": candidate.enabled,
            "credential_reference": candidate.credential, "credential_present": candidate.credential_present,
            "data_classes": list(candidate.data_classes), "status": status,
        })
    usable = catalog.usable(data_class)
    if not usable:
        raise ModelConfigError(f"No usable model candidate for data class '{data_class}'")
    return {"data_class": data_class, "legacy": catalog.legacy, "candidates": items,
            "usable_order": [c.alias for c in usable]}


def select_candidate(catalog: ModelCatalog, data_class: str, tried: set[str],
                     cooldowns: dict[str, float], now: float, *,
                     allow_paid: bool = False, paid_alias: str | None = None) -> Candidate | None:
    """Pick the next usable candidate in priority order.

    Automatic candidates are tried before any paid fallback. A candidate in
    cooldown, already tried for this task, disabled, missing its credential or
    not allowed for this data class is skipped. When allow_paid is set, only
    the specifically approved paid alias (if given) may be used.
    """
    for candidate in catalog.auto_candidates(data_class):
        if candidate.alias in tried:
            continue
        if cooldowns.get(candidate.pool_key, 0) > now:
            continue
        return candidate
    if not allow_paid:
        return None
    for candidate in catalog.paid_candidates(data_class):
        if candidate.alias in tried:
            continue
        if paid_alias is not None and candidate.alias != paid_alias:
            continue
        if cooldowns.get(candidate.pool_key, 0) > now:
            continue
        return candidate
    return None
