"""`mp tags enrich [--apply]`: give every recipe in Mealie its cuisine, protein and meal tags (ticket 40).

It reads every recipe, asks the `fast` tier (batches in parallel) for its cuisines, meals and main
proteins, and writes `reports/enrich_tags.csv`. The model's protein answer is used; the keyword rules
are only a fallback. With `apply` it creates the approved tags that are missing, adds the new tags, and
removes tags that have become obsolete (`Salmon` next to `Fish`, `Asian` next to `Thai`; never a
protected tag, never `Fusion`). Answers are cached in `reports/enrich_llm_cache.json`, so `--apply`
after a dry run asks nothing again. Overrides in the CSV win and are kept across runs.
"""

import csv
import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from mealie_pipeline.adapters.llm import LLMBackend, LLMError, UsageLimited
from mealie_pipeline.adapters.mealie import MealieGateway, Tag
from mealie_pipeline.cuisine import CuisineRules, MealRules
from mealie_pipeline.errors import MealieError
from mealie_pipeline.protein import ProteinRules, detect, mealie_recipe_text, tag_key

CSV_PATH = Path("reports") / "enrich_tags.csv"
APPLIED_PATH = Path("reports") / "enrich_tags_applied.csv"
CACHE_PATH = Path("reports") / "enrich_llm_cache.json"
CSV_COLUMNS = ["slug", "name", "link", "current_tags", "add", "remove", "why", "override", "result"]
LLM_BATCH = 20  # recipes per call
MAX_LINES = 25  # ingredient lines sent per recipe
MAX_STEPS = 3  # steps sent per recipe


@dataclass
class Rules:
    cuisine: CuisineRules
    meals: MealRules
    proteins: ProteinRules

    def approved(self) -> list[str]:
        return list(dict.fromkeys([*self.cuisine.all_tags(), *self.meals.tags, *self.proteins.tags]))

    def canonical(self, name: str) -> str | None:
        key = tag_key(name)
        return next((t for t in self.approved() if tag_key(t) == key), None)


@dataclass
class _Row:
    slug: str
    name: str = ""
    link: str = ""
    current: list[dict[str, Any]] = field(default_factory=list)
    answer: dict[str, list[str]] | None = None
    proposed: list[str] = field(default_factory=list)
    override: str = ""
    locked: bool = False
    status: str = ""  # blocked | unchanged | locked | todo | applied | failed | no-answer
    error: str = ""
    notes: list[str] = field(default_factory=list)
    add: list[str] = field(default_factory=list)
    remove: dict[str, str] = field(default_factory=dict)  # tag -> why

    @property
    def result(self) -> str:
        text = {
            "locked": "locked (skipped)",
            "todo": "would change",
            "applied": "changed",
            "failed": f"failed: {self.error}",
        }.get(self.status, self.status)
        return "; ".join([*self.notes, text])

    def csv_row(self) -> dict[str, str]:
        return {
            "slug": self.slug,
            "name": self.name,
            "link": self.link,
            "current_tags": ", ".join(t.get("name") or "" for t in self.current),
            "add": ", ".join(self.add),
            "remove": ", ".join(self.remove),
            "why": "; ".join(f"{t}: {why}" for t, why in self.remove.items()),
            "override": self.override,
            "result": self.result,
        }


@dataclass
class EnrichReport:
    csv_path: Path
    changed: list[str] = field(default_factory=list)  # slugs that changed (or would)
    created_tags: list[str] = field(default_factory=list)
    locked: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    asked: int = 0  # recipes sent to the model


def _entries(override: str) -> list[str]:
    return [e.strip() for e in override.replace(";", ",").split(",") if e.strip()]


def _read_overrides(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return {row["slug"]: row.get("override") or "" for row in csv.DictReader(handle) if row.get("slug")}


def _schema(rules: Rules) -> dict[str, Any]:
    def names(values: list[str]) -> dict[str, Any]:
        return {"type": "array", "items": {"type": "string", "enum": values}}

    return {
        "type": "object",
        "properties": {
            "recipes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "slug": {"type": "string"},
                        "cuisines": names(rules.cuisine.choices()),
                        "meals": names(rules.meals.tags),
                        "proteins": names(list(rules.proteins.tags)),
                    },
                    "required": ["slug", "cuisines", "meals", "proteins"],
                },
            }
        },
        "required": ["recipes"],
    }


def _item(row: _Row, recipe: dict[str, Any]) -> dict[str, Any]:
    steps = [s.get("text") or "" for s in recipe.get("recipeInstructions") or []][:MAX_STEPS]
    return {
        "slug": row.slug,
        "name": row.name,
        "ingredients": mealie_recipe_text(recipe).ingredients[:MAX_LINES],
        "steps": [s[:300] for s in steps],
        "tags": [t.get("name") for t in row.current],
    }


def _ask(
    batch: list[tuple[_Row, dict[str, Any]]], llm: LLMBackend, rules: Rules, tier: str
) -> tuple[dict[str, dict[str, list[str]]], str | None]:
    """One call. Returns the answers by slug and a warning when the call failed."""
    prompt = (
        f"Cuisines: {json.dumps(rules.cuisine.choices(), ensure_ascii=False)}\n"
        f"Meals: {json.dumps(rules.meals.tags)}\n"
        f"Proteins: {json.dumps(list(rules.proteins.tags), ensure_ascii=False)}\n\n"
        f"Recipes:\n{json.dumps([_item(r, rec) for r, rec in batch], ensure_ascii=False, indent=1)}"
    )
    try:
        answer = llm.complete("enrich_tags", prompt, _schema(rules), tier)  # type: ignore[arg-type]
    except UsageLimited as err:
        return {}, f"stopped at a usage limit: {err}"
    except LLMError as err:
        return {}, f"failed for {len(batch)} recipes: {err}"
    found: dict[str, dict[str, list[str]]] = {}
    for item in answer.get("recipes") or []:
        found[str(item.get("slug"))] = {
            key: [str(v) for v in item.get(key) or []] for key in ("cuisines", "meals", "proteins")
        }
    return found, None


def _ask_all(
    todo: list[tuple[_Row, dict[str, Any]]],
    llm: LLMBackend,
    rules: Rules,
    tier: str,
    parallel: int,
    report: EnrichReport,
) -> dict[str, dict[str, list[str]]]:
    batches = [todo[i : i + LLM_BATCH] for i in range(0, len(todo), LLM_BATCH)]
    answers: dict[str, dict[str, list[str]]] = {}
    with ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
        for found, warning in pool.map(lambda b: _ask(b, llm, rules, tier), batches):
            answers.update(found)
            if warning:
                report.warnings.append(f"{tier} tier {warning}")
    report.asked += len(todo)
    return answers


def _read_cache(path: Path) -> dict[str, dict[str, list[str]]]:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        return {}


def _propose(row: _Row, recipe: dict[str, Any], rules: Rules) -> list[str]:
    """The tags this recipe should carry in these dimensions. The model's protein answer is the
    authority (the keyword rules over-tag cheese, eggs and bacon that are only an ingredient); the
    keyword rules are used only when the model was not asked about proteins."""
    answer = row.answer or {}
    current = [t.get("name") or "" for t in row.current]
    if "proteins" in answer:
        proteins = [p for n in answer["proteins"] if (p := rules.proteins.canonical(n))]
    else:
        proteins = list(detect(mealie_recipe_text(recipe), rules.proteins))
    cuisines = rules.cuisine.expand(answer.get("cuisines", []))
    meals = rules.meals.apply(answer.get("meals", []), current)
    return list(dict.fromkeys([*proteins, *cuisines, *meals]))


def _decide(row: _Row, rules: Rules) -> None:
    """Fills `add` and `remove` from the proposal and the override; sets the status."""
    entries = _entries(row.override)
    if any(e.casefold() == "block" for e in entries):
        row.status = "blocked"
        return
    have = {tag_key(t.get("name") or ""): t.get("name") or "" for t in row.current}
    final = list(row.proposed)
    forced_out: list[str] = []
    forced_in: list[str] = []
    for entry in entries:
        sign, name = (entry[0], entry[1:].strip()) if entry[0] in "+-" else ("+", entry)
        tag = rules.canonical(name) or next((have[k] for k in have if k == tag_key(name)), None)
        if tag is None:
            row.notes.append(f"unknown override {entry!r}")
        elif sign == "-":
            forced_out.append(tag)
            final = [t for t in final if tag_key(t) != tag_key(tag)]
        else:
            forced_in.append(tag)
            if tag_key(tag) not in {tag_key(t) for t in final}:
                final.append(tag)
    row.add = [t for t in final if tag_key(t) not in have]
    everything = [*have.values(), *row.add]
    removals = rules.cuisine.removals(everything)
    keep = {tag_key(t) for t in forced_in}
    row.remove = {t: why for t, why in removals.items() if tag_key(t) not in keep}
    for tag in forced_out:
        if tag_key(tag) in have and tag_key(tag) not in {tag_key(t) for t in row.remove}:
            row.remove[have[tag_key(tag)]] = "override"
    protected = {tag_key(t) for t in rules.cuisine.protected}
    row.remove = {t: why for t, why in row.remove.items() if tag_key(t) not in protected}
    if not row.add and not row.remove:
        row.status = "unchanged"
    elif row.locked:
        row.status = "locked"
    else:
        row.status = "todo"


def run_enrich(
    mealie: MealieGateway,
    llm: LLMBackend,
    rules: Rules,
    workspace: Path,
    *,
    apply: bool,
    limit: int | None = None,
    refresh: bool = False,
    parallel: int = 2,
    now: Callable[[], datetime],
) -> EnrichReport:
    csv_path = workspace / CSV_PATH
    report = EnrichReport(csv_path)
    overrides = _read_overrides(csv_path)
    cache_path = workspace / CACHE_PATH
    cache = {} if refresh else _read_cache(cache_path)

    rows: list[_Row] = []
    recipes: dict[str, dict[str, Any]] = {}
    summaries = mealie.list_recipe_summaries()
    for summary in summaries[:limit] if limit else summaries:
        slug = str(summary.get("slug"))
        row = _Row(
            slug,
            name=summary.get("name") or "",
            link=mealie.recipe_url(slug),
            override=overrides.get(slug, ""),
        )
        rows.append(row)
        try:
            recipe = mealie.get_recipe(slug)
        except MealieError as err:
            row.status, row.error = "failed", str(err)
            report.failed.append(slug)
            continue
        recipes[slug] = recipe
        row.name = recipe.get("name") or row.name
        row.current = list(recipe.get("tags") or [])
        row.locked = bool((recipe.get("settings") or {}).get("locked"))
        row.answer = cache.get(slug)

    readable = [r for r in rows if r.slug in recipes]
    pending = [(r, recipes[r.slug]) for r in readable if r.answer is None and not _is_blocked(r)]
    for slug, answer in _ask_all(pending, llm, rules, "fast", parallel, report).items():
        if slug in recipes:
            cache[slug] = answer
    # Haiku found no cuisine: ask once more at the strong tier (the model is told nothing new, it
    # is simply the better judge).
    unclear = [(r, recipes[r.slug]) for r, _ in pending if not (cache.get(r.slug) or {}).get("cuisines")]
    for slug, answer in _ask_all(unclear, llm, rules, "strong", parallel, report).items():
        if answer.get("cuisines"):
            cache[slug] = answer
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")

    for row in readable:
        row.answer = cache.get(row.slug)
        if _is_blocked(row):
            row.status = "blocked"
            continue
        if row.answer is None:
            row.status = "no-answer"
            continue
        row.proposed = _propose(row, recipes[row.slug], rules)
        _decide(row, rules)
        if row.status == "locked":
            report.locked.append(row.slug)

    todo = [r for r in readable if r.status == "todo"]
    if apply:
        _apply(mealie, todo, rules, report)
        _log_applied(workspace, [r for r in todo if r.status == "applied"], now)
    else:
        report.changed = [r.slug for r in todo]

    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(r.csv_row() for r in rows)
    return report


def _is_blocked(row: _Row) -> bool:
    return any(e.casefold() == "block" for e in _entries(row.override))


def _apply(mealie: MealieGateway, todo: list[_Row], rules: Rules, report: EnrichReport) -> None:
    """Creates each missing approved tag once, then PATCHes current - removed + added per recipe."""
    by_key: dict[str, Tag] = {tag_key(t.name): t for t in mealie.catalog().tags}
    for row in todo:
        try:
            added: list[Tag] = []
            for name in row.add:
                tag = by_key.get(tag_key(name))
                if tag is None:
                    tag = by_key[tag_key(name)] = mealie.create_tag(name)
                    report.created_tags.append(name)
                added.append(tag)
            gone = {tag_key(t) for t in row.remove}
            kept = [t for t in row.current if tag_key(t.get("name") or "") not in gone]
            payload = {"tags": kept + [{"id": t.id, "name": t.name, "slug": t.slug} for t in added]}
            mealie.patch_recipe(row.slug, payload)
        except MealieError as err:
            row.status, row.error = "failed", str(err)
            report.failed.append(row.slug)
            continue
        row.status = "applied"
        row.current = payload["tags"]
        report.changed.append(row.slug)


def _log_applied(workspace: Path, rows: list[_Row], now: Callable[[], datetime]) -> None:
    if not rows:
        return
    path = workspace / APPLIED_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not path.is_file()
    with path.open("a", encoding="utf-8-sig" if new_file else "utf-8", newline="") as handle:
        writer = csv.writer(handle)
        if new_file:
            writer.writerow(["slug", "added_tags", "removed_tags", "applied_at"])
        for row in rows:
            writer.writerow(
                [row.slug, ", ".join(row.add), ", ".join(row.remove), now().isoformat(timespec="seconds")]
            )
