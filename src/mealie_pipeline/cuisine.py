"""Cuisine and Meal Tags (pure): `config/cuisine_tags.yaml` and `config/meal_tags.yaml` (ticket 40).

A recipe's cuisines are country tags (or a broad tag for a whole region); each country brings its
region tag(s), and a dish whose countries share no region is fusion. Meal tags are dropped for
desserts, drinks and snacks. The same functions serve the tag stage (new recipes) and the
`mp tags enrich` backfill.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from mealie_pipeline.protein import tag_key


def _canonical(name: str, names: list[str]) -> str | None:
    key = tag_key(name)
    return next((n for n in names if tag_key(n) == key), None)


@dataclass(frozen=True)
class CuisineRules:
    countries: dict[str, list[str]]  # country tag -> its region tags
    regions: list[str] = field(default_factory=list)
    broad: dict[str, list[str]] = field(default_factory=dict)  # broad tag -> regions it covers
    fusion_tag: str = ""
    obsolete: dict[str, str] = field(default_factory=dict)  # obsolete tag -> replacement
    protected: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> "CuisineRules":
        data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cls(
            countries={str(c): [str(r) for r in rs or []] for c, rs in (data.get("countries") or {}).items()},
            regions=[str(r) for r in data.get("regions") or []],
            broad={str(b): [str(r) for r in rs or []] for b, rs in (data.get("broad") or {}).items()},
            fusion_tag=str(data.get("fusion_tag") or ""),
            obsolete={str(k): str(v) for k, v in (data.get("obsolete") or {}).items()},
            protected=[str(t) for t in data.get("protected") or []],
        )

    def choices(self) -> list[str]:
        """What the LLM may name as a cuisine: countries, then broad tags."""
        return [*self.countries, *self.broad]

    def all_tags(self) -> list[str]:
        """Every tag this dimension can add, for creation and `mp doctor`."""
        found = [*self.countries, *self.regions, *self.broad]
        if self.fusion_tag:
            found.append(self.fusion_tag)
        return list(dict.fromkeys(found))

    def dimension_keys(self) -> set[str]:
        return {tag_key(t) for t in self.all_tags()}

    def expand(self, chosen: list[str]) -> list[str]:
        """Cuisine tags for the LLM's choice: countries, then their regions, then `Fusion` when the
        countries share no region. Unknown names are dropped; a broad tag stands alone."""
        countries: list[str] = []
        broad: list[str] = []
        for name in chosen:
            if (country := _canonical(name, list(self.countries))) is not None:
                countries.append(country)
            elif (b := _canonical(name, list(self.broad))) is not None:
                broad.append(b)
        countries = list(dict.fromkeys(countries))
        regions = [r for c in countries for r in self.countries[c]]
        covered = {r for c in countries for r in self.countries[c]}
        broad = [b for b in dict.fromkeys(broad) if not covered & set(self.broad[b])]
        fusion = self._is_fusion(countries)
        result = [*countries, *dict.fromkeys(regions), *broad]
        if fusion and self.fusion_tag:
            result.append(self.fusion_tag)
        return result

    def _is_fusion(self, countries: list[str]) -> bool:
        if len(countries) < 2:
            return False
        shared = set(self.countries[countries[0]])
        for country in countries[1:]:
            shared &= set(self.countries[country])
        return not shared

    def removals(self, tags: list[str]) -> dict[str, str]:
        """Tags on a recipe that are now obsolete, with the reason. Protected tags never appear.
        `tags` is the recipe's full tag list after additions."""
        keys = {tag_key(t): t for t in tags}
        protected = {tag_key(t) for t in self.protected}
        found: dict[str, str] = {}
        for old, new in self.obsolete.items():
            if tag_key(old) in keys and tag_key(new) in keys:
                found[keys[tag_key(old)]] = f"replaced by {new}"
        countries = [t for t in tags if _canonical(t, list(self.countries))]
        covered = {
            r for c in countries if (k := _canonical(c, list(self.countries))) for r in self.countries[k]
        }
        for broad, regions in self.broad.items():
            if tag_key(broad) in keys and covered & set(regions):
                found[keys[tag_key(broad)]] = "a country of that region is tagged"
        if self.fusion_tag and tag_key(self.fusion_tag) in keys:
            real = [_canonical(c, list(self.countries)) for c in countries]
            if countries and not self._is_fusion([c for c in real if c]):
                found[keys[tag_key(self.fusion_tag)]] = "the recipe is not fusion"
        return {t: why for t, why in found.items() if tag_key(t) not in protected}


@dataclass(frozen=True)
class MealRules:
    tags: list[str]
    none_for: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> "MealRules":
        data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cls(
            tags=[str(t) for t in data.get("tags") or []],
            none_for=[str(t) for t in data.get("none_for") or []],
        )

    def apply(self, chosen: list[str], recipe_tags: list[str]) -> list[str]:
        """Meal tags from the LLM's choice (approved names only), none when any of the recipe's
        tags says dessert, drink, snack or similar."""
        skip = {tag_key(t) for t in self.none_for}
        if any(tag_key(t) in skip for t in recipe_tags):
            return []
        found = [m for n in chosen if (m := _canonical(n, self.tags)) is not None]
        return list(dict.fromkeys(found))
