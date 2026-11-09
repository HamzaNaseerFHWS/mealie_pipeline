"""Ticket 40 at the pure-module seam: cuisine regions, fusion, obsolete tags and meal tags."""

from pathlib import Path

from mealie_pipeline.cuisine import CuisineRules, MealRules

CONFIG = Path(__file__).parents[1] / "config"
CUISINE = CuisineRules.load(CONFIG / "cuisine_tags.yaml")
MEAL = MealRules.load(CONFIG / "meal_tags.yaml")


def test_a_country_brings_its_region():
    assert CUISINE.expand(["Thai"]) == ["Thai", "South East Asia"]
    assert CUISINE.expand(["Italian"]) == ["Italian", "Mediterranean", "Europe"]


def test_fusion_of_two_regions_gets_both_cuisines_and_fusion():
    assert CUISINE.expand(["Indian", "Italian"]) == [
        "Indian",
        "Italian",
        "South Asia",
        "Mediterranean",
        "Europe",
        "Fusion",
    ]


def test_two_countries_of_one_region_are_not_fusion():
    assert "Fusion" not in CUISINE.expand(["Indian", "Pakistani"])
    assert "Fusion" not in CUISINE.expand(["Italian", "Spanish"])


def test_unknown_names_are_dropped_and_matching_ignores_case():
    assert CUISINE.expand(["thai", "Martian"]) == ["Thai", "South East Asia"]


def test_a_broad_tag_stands_alone_but_not_next_to_a_country_of_its_region():
    assert CUISINE.expand(["Asian"]) == ["Asian"]
    assert CUISINE.expand(["Asian", "Thai"]) == ["Thai", "South East Asia"]


def test_obsolete_tags_are_found_but_wild_and_unrelated_tags_are_not():
    tags = ["Salmon", "Fish", "Asian", "Thai", "South East Asia", "Fusion", "Wild", "Dinner"]
    assert set(CUISINE.removals(tags)) == {"Salmon", "Asian"}  # Fusion is never removed automatically


def test_salmon_stays_without_fish_and_fusion_is_never_removed():
    assert CUISINE.removals(["Salmon"]) == {}
    assert CUISINE.removals(["Indian", "Italian", "Fusion"]) == {}
    assert CUISINE.removals(["Thai", "Fusion"]) == {}


def test_a_protected_tag_is_never_removed():
    rules = CuisineRules(countries={}, obsolete={"Wild": "Fish"}, protected=["Wild"])
    assert rules.removals(["Wild", "Fish"]) == {}


def test_meals_are_approved_names_only_and_can_be_several():
    assert MEAL.apply(["Lunch", "dinner", "Brunch"], ["Soup"]) == ["Lunch", "Dinner"]


def test_desserts_drinks_and_snacks_get_no_meal_tag():
    for tag in ("Dessert", "Drink", "Snack"):
        assert MEAL.apply(["Dinner"], [tag, "Chocolate"]) == []
