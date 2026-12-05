"""Model catalogue loader and alias/effort resolution."""
from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

ProviderRoute = Literal["anthropic", "gemini", "openrouter"]
FreehandProvider = Literal["anthropic", "openai-chat"]

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CATALOG_PATH = REPO_ROOT / "contracts" / "models.toml"


class ModelSpec(BaseModel):
    key: str
    aliases: list[str] = Field(default_factory=list)
    display_name: str
    default_lineup: bool = False
    provider_route: ProviderRoute
    freehand_provider: FreehandProvider
    model_id: str
    upstream_base_url: str
    inference_path: str
    key_env: str
    default_effort: str = "high"
    allowed_efforts: list[str] = Field(default_factory=lambda: ["low", "medium", "high", "xhigh"])
    context_window: int | None = None


class ResolvedAgentModel(BaseModel):
    model_alias: str
    display_name: str
    provider_route: ProviderRoute
    freehand_provider: FreehandProvider
    model_id: str
    upstream_base_url: str
    inference_path: str
    key_env: str
    reasoning_effort: str
    context_window: int | None = None


class ModelCatalog:
    def __init__(self, specs: list[ModelSpec]) -> None:
        self._specs: dict[str, ModelSpec] = {}
        self._lookup: dict[str, ModelSpec] = {}
        for spec in specs:
            self._specs[spec.key] = spec
            self._lookup[spec.key.lower()] = spec
            self._lookup[spec.model_id.lower()] = spec
            for alias in spec.aliases:
                self._lookup[alias.lower()] = spec

    @property
    def specs(self) -> list[ModelSpec]:
        return list(self._specs.values())

    def resolve(self, name: str, effort_override: str | None = None) -> ResolvedAgentModel:
        raw = name.strip()
        # Allow inline effort override syntax such as "opus:medium" or "gemini@low"
        if effort_override is None and "@" in raw:
            raw, effort_override = raw.rsplit("@", 1)
        spec = self._lookup.get(raw.lower())
        if spec is None:
            known = ", ".join(sorted(self._specs))
            raise ValueError(f"Unknown model {name!r}. Known models: {known}")
        effort = (effort_override or spec.default_effort).strip().lower()
        if spec.allowed_efforts and effort not in spec.allowed_efforts:
            raise ValueError(
                f"Invalid reasoning effort {effort!r} for {spec.display_name}. "
                f"Allowed: {', '.join(spec.allowed_efforts)}"
            )
        return ResolvedAgentModel(
            model_alias=spec.key,
            display_name=spec.display_name,
            provider_route=spec.provider_route,
            freehand_provider=spec.freehand_provider,
            model_id=spec.model_id,
            upstream_base_url=spec.upstream_base_url,
            inference_path=spec.inference_path,
            key_env=spec.key_env,
            reasoning_effort=effort,
            context_window=spec.context_window,
        )

    def default_lineup(self) -> list[ResolvedAgentModel]:
        defaults = [self.resolve(spec.key) for spec in self._specs.values() if spec.default_lineup]
        if len(defaults) < 2:
            raise ValueError("Model catalog must mark at least 2 models with default_lineup = true.")
        return defaults

    def resolve_lineup(self, specs: list[str] | None = None) -> list[ResolvedAgentModel]:
        if not specs:
            return self.default_lineup()
        if len(specs) < 2:
            raise ValueError("A session requires at least 2 agents.")
        return [self.resolve(item) for item in specs]


def load_catalog(path: Path | None = None) -> ModelCatalog:
    target = path or DEFAULT_CATALOG_PATH
    data = tomllib.loads(target.read_text(encoding="utf-8"))
    models_tbl = data.get("models")
    if not isinstance(models_tbl, dict) or not models_tbl:
        raise ValueError(f"No [models.*] entries found in {target}")
    specs = [ModelSpec(key=k, **v) for k, v in models_tbl.items()]
    return ModelCatalog(specs)
