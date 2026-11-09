"""Ticket 40 at the pipeline seam: `mp tags enrich [--apply]` over every recipe in Mealie, and the
cuisine, protein and meal tags on a newly uploaded recipe."""

import csv
import re
from pathlib import Path

import pytest

from mealie_pipeline.adapters.fake_llm import FakeLLM
from mealie_pipeline.adapters.llm import LLMError
from tests.helpers import recipe_llm
from tests.test_pipeline_seam import (
    TOKEN,
    URL,
    clean_environment,  # noqa: F401  (autouse fixture)
    load,
)
from tests.test_protein_tags_seam import ProteinWorld, RecordingMealie, add_recipe, tags_of

__all__ = ["clean_environment"]

CONFIG = Path(__file__).parents[1] / "config"
CATALOG = ["Dinner", "Dessert", "Drink", "Chicken", "Salmon", "Fish", "Asian", "Fusion", "Wild", "Indian"]


def answers_for(table: dict[str, dict]):
    """A scripted `enrich_tags` model: looks up each slug in the prompt in `table`."""

    def respond(prompt: str) -> dict:
        slugs = re.findall(r'"slug": "([^"]+)"', prompt)
        return {
            "recipes": [
                {"slug": s, "cuisines": [], "meals": [], "proteins": [], **table.get(s, {})} for s in slugs
            ]
        }

    return respond


@pytest.fixture
def world(tmp_path) -> ProteinWorld:
    world = ProteinWorld(tmp_path)
    for name in ("protein_tags.yaml", "cuisine_tags.yaml", "meal_tags.yaml"):
        (tmp_path / "config" / name).write_text((CONFIG / name).read_text(encoding="utf-8"), encoding="utf-8")
    world.mealie = RecordingMealie(token=TOKEN, tags=CATALOG, foods=["onion"])
    world.llm = FakeLLM()
    return world


def rows(world: ProteinWorld) -> dict[str, dict[str, str]]:
    path = world.workspace / "reports" / "enrich_tags.csv"
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return {row["slug"]: row for row in csv.DictReader(handle)}


def test_a_dry_run_proposes_tags_and_changes_nothing(world: ProteinWorld):
    pizza = add_recipe(world, "Butter Chicken Pizza", lines=["1 kg chicken"])
    world.llm.script(
        "enrich_tags",
        answers_for(
            {pizza: {"cuisines": ["Indian", "Italian"], "meals": ["Dinner"], "proteins": ["Chicken"]}}
        ),
    )

    result = world.invoke("tags", "enrich")

    assert result.exit_code == 0, result.output
    assert world.mealie.writes == []
    row = rows(world)[pizza]
    assert row["add"] == "Chicken, Indian, Italian, South Asia, Mediterranean, Europe, Fusion, Dinner"


def test_apply_adds_creates_missing_approved_tags_and_is_idempotent(world: ProteinWorld):
    dal = add_recipe(world, "Dal Tadka", lines=["1 cup masoor"])
    world.llm.script(
        "enrich_tags",
        answers_for({dal: {"cuisines": ["Indian"], "meals": ["Lunch", "Dinner"], "proteins": ["Lentils"]}}),
    )

    first = world.invoke("tags", "enrich", "--apply")
    writes = len(world.mealie.writes)
    second = world.invoke("tags", "enrich", "--apply")

    assert first.exit_code == 0, first.output
    assert set(tags_of(world, dal)) == {"Indian", "South Asia", "Lunch", "Dinner", "Lentils"}
    assert ("create_tag", "Lunch") in world.mealie.writes
    assert ("create_tag", "Pakistani") not in world.mealie.writes  # only tags in use are created
    assert second.exit_code == 0
    assert len(world.mealie.writes) == writes  # nothing new on the second run


def test_a_vegetarian_dish_gets_a_plant_protein_from_the_model(world: ProteinWorld):
    saag = add_recipe(world, "Palak Curry", lines=["200 g spinach"])
    world.llm.script("enrich_tags", answers_for({saag: {"cuisines": ["Indian"], "proteins": ["Tofu"]}}))

    world.invoke("tags", "enrich", "--apply")

    assert "Tofu" in tags_of(world, saag)


def test_a_dessert_gets_no_meal_tag(world: ProteinWorld):
    cake = add_recipe(world, "Chocolate Cake", lines=["200 g butter"], tags=["Dessert"])
    world.llm.script("enrich_tags", answers_for({cake: {"cuisines": ["French"], "meals": ["Dinner"]}}))

    world.invoke("tags", "enrich", "--apply")

    assert "Dinner" not in tags_of(world, cake)


def test_obsolete_tags_are_removed_but_wild_and_fusion_stay(world: ProteinWorld):
    fish = add_recipe(
        world, "Thai Salmon", lines=["2 salmon fillets"], tags=["Salmon", "Asian", "Fusion", "Wild"]
    )
    world.llm.script(
        "enrich_tags", answers_for({fish: {"cuisines": ["Thai"], "meals": ["Dinner"], "proteins": ["Fish"]}})
    )

    world.invoke("tags", "enrich", "--apply")

    tags = set(tags_of(world, fish))
    assert not tags & {"Salmon", "Asian"}
    assert "Fusion" in tags  # never removed automatically
    assert {"Wild", "Fish", "Thai", "South East Asia", "Dinner"} <= tags


def test_an_override_can_block_a_recipe_or_keep_a_tag(world: ProteinWorld):
    a = add_recipe(world, "Fish Curry", lines=["fish"], tags=["Salmon"])
    b = add_recipe(world, "Chicken Karahi", lines=["chicken"])
    world.llm.script(
        "enrich_tags", answers_for({a: {"cuisines": ["Indian"]}, b: {"cuisines": ["Pakistani"]}})
    )
    world.invoke("tags", "enrich")
    path = world.workspace / "reports" / "enrich_tags.csv"
    with path.open(encoding="utf-8-sig", newline="") as handle:
        table = list(csv.DictReader(handle))
    for row in table:
        row["override"] = "+Salmon" if row["slug"] == a else "block"
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(table[0]))
        writer.writeheader()
        writer.writerows(table)

    world.invoke("tags", "enrich", "--apply")

    assert "Salmon" in tags_of(world, a)
    assert tags_of(world, b) == []


def test_locked_recipes_are_skipped(world: ProteinWorld):
    locked = add_recipe(world, "Karahi", lines=["chicken"], locked=True)
    world.llm.script("enrich_tags", answers_for({locked: {"cuisines": ["Pakistani"]}}))

    result = world.invoke("tags", "enrich", "--apply")

    assert f"locked: {locked}" in result.output
    assert tags_of(world, locked) == []


def test_apply_after_a_dry_run_asks_the_model_nothing_again(world: ProteinWorld):
    add_recipe(world, "Karahi", lines=["chicken"])
    world.llm.script("enrich_tags", answers_for({}))
    world.invoke("tags", "enrich")
    calls = len(world.llm.calls)

    world.invoke("tags", "enrich", "--apply")

    assert len(world.llm.calls) == calls


def test_an_unclear_cuisine_is_asked_again_at_the_strong_tier(world: ProteinWorld):
    odd = add_recipe(world, "Mystery Bowl", lines=["rice"])
    world.llm.script("enrich_tags", answers_for({}))

    world.invoke("tags", "enrich")

    assert [c.tier for c in world.llm.calls] == ["fast", "strong"]
    assert odd in rows(world)


def test_a_model_failure_leaves_the_recipe_untouched_and_reported(world: ProteinWorld):
    add_recipe(world, "Karahi", lines=["chicken"])
    world.llm.script("enrich_tags", LLMError("down"))

    result = world.invoke("tags", "enrich", "--apply")

    assert "warning" in result.output
    assert world.mealie.writes == []


def test_doctor_lists_approved_tags_missing_from_mealie(world: ProteinWorld):
    result = world.invoke("doctor")

    assert "Approved tags" in result.output
    assert "Pakistani" in result.output


def new_recipe_world(world: ProteinWorld, **extra) -> None:
    world.mealie = RecordingMealie(
        token=TOKEN, tags=["Dinner", "Soup", "Salad", "Vegan"], foods=["Salt", "onion"]
    )
    recipe = load("llm_extract_okra.json")
    recipe["tag_choices"] = [{"tag": "Soup", "reason": "a soup"}]
    recipe.update(extra)
    world.llm = recipe_llm()
    world.llm.script("extract", recipe)
    world.invoke("add", URL)


def test_a_new_recipe_gets_cuisine_regions_fusion_meal_and_protein_outside_the_cap(
    world: ProteinWorld,
):
    new_recipe_world(
        world,
        name="Tofu Pizza",
        cuisines=["Indian", "Italian"],
        meals=["Lunch", "Dinner"],
        main_proteins=["Tofu"],
        tag_choices=[{"tag": t, "reason": "x"} for t in ("Soup", "Salad", "Vegan")],
    )

    result = world.invoke("run")

    assert result.exit_code == 0, result.output
    (uploaded,) = world.mealie.recipes.values()
    names = {t["name"] for t in uploaded["tags"]}
    assert {
        "Indian",
        "Italian",
        "South Asia",
        "Mediterranean",
        "Europe",
        "Fusion",
        "Lunch",
        "Dinner",
    } <= names
    assert "Tofu" in names
    assert {"Soup", "Salad", "Vegan"} <= names  # the general tags keep their own slots
    assert ("create_tag", "Tofu") in world.mealie.writes


def test_the_extraction_schema_restricts_the_three_new_fields_to_the_approved_lists(
    world: ProteinWorld,
):
    new_recipe_world(world, name="Chicken Bhindi", cuisines=["Indian"])

    world.invoke("run")

    schema = next(c.schema for c in world.llm.calls if c.task == "extract")
    props = schema["properties"]
    assert "Indian" in props["cuisines"]["items"]["enum"]
    assert props["meals"]["items"]["enum"] == ["Breakfast", "Lunch", "Dinner"]
    assert "Tofu" in props["main_proteins"]["items"]["enum"]


def test_a_cuisine_outside_the_approved_list_is_not_created(world: ProteinWorld):
    new_recipe_world(world, name="Chicken Bhindi", cuisines=["Klingon"])

    world.invoke("run")

    assert ("create_tag", "Klingon") not in world.mealie.writes


def test_the_model_decides_the_protein_not_the_keywords(world: ProteinWorld):
    cake = add_recipe(world, "Cheese Garlic Bread", lines=["1 loaf", "100 g cheese", "1 egg"])
    world.llm.script("enrich_tags", answers_for({cake: {"cuisines": ["Italian"], "proteins": []}}))

    world.invoke("tags", "enrich", "--apply")

    assert not set(tags_of(world, cake)) & {"Cheese", "Eggs"}
