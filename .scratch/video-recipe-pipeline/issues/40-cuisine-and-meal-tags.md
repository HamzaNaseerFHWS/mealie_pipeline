# 40: Every recipe gets a cuisine, a main protein and a meal tag

**What to build:** Three tag dimensions are applied to every recipe, new and existing:

1. **Cuisine** (the place): `Indian`, `Italian`, ... A fusion dish gets every cuisine that applies (Indian + Italian).
2. **Main protein**: the existing Protein Tags (`config/protein_tags.yaml`, ticket 25). A vegetarian dish gets the closest plant protein (Tofu, Chickpeas, Lentils, Beans, Paneer, Soy chunks) instead of a meat. No protein for desserts, drinks and most sides.
3. **Meal type**: `Breakfast`, `Lunch`, `Dinner`. A recipe may have more than one (a dish that suits lunch and dinner). **Desserts, drinks and snacks get no meal tag.**

Today cuisine and meal type are only part of the LLM's loose "pick 1 to 6 existing tags" choice, so nothing guarantees them, and old recipes never get them.

**Decisions (user, 2026-11-09):** multiple meal tags allowed; desserts/drinks/snacks have no meal tag; the pipeline may create the approved cuisine and meal tags (same exception as Protein Tags); this work is one ticket.

## Part 1: Tag set (HITL, with the user, first)

- Re-pull the Mealie tags (`GET /api/organizers/tags?perPage=-1`; 53 on 2026-10-10). Mark each as cuisine, protein, meal type or other.
- Agree the exact spellings with the user: the cuisine list (existing style, `Indian` not `India`; add missing ones such as Pakistani, Turkish, Korean, Japanese, Thai, German, Chinese) and whether the protein list stays as is.
- Tidy-ups (duplicates, typos) are done by the user in Mealie; the pipeline never merges or deletes tags.
- Record the result in `config/cuisine_tags.yaml` and `config/meal_tags.yaml`, and answer wayfinder 20.

## Part 2: New recipes

- The extraction returns separate fields for `cuisines` (one or more), `meals` (zero or more) and the main protein, each restricted by the schema to the approved lists. These do not count against `MAX_TAGS`; the other tags keep their slots.
- Protein stays hybrid: keyword detection first, then the LLM for recipes with none or an ambiguous result, including the plant-protein fallback for vegetarian dishes.
- A tag in the approved lists that is missing from Mealie is created (exception limited to those lists, case-insensitive match against existing tags). Any other tag still must already exist.

## Part 3: Existing recipes

- Generalise `mp tags protein` into `mp tags enrich [--apply]` (keep `mp tags protein` working). Dry run by default: `reports/enrich_tags.csv` with current tags, proposed cuisine/protein/meal tags and an `override` column that wins and is kept across runs.
- Cuisine and meal type come from batched `fast`-tier LLM calls (about 20 recipes per call, name + ingredients + a step excerpt), restricted to the approved lists.
- `--apply` creates missing approved tags, then PATCHes current tags plus new ones. **It may also remove obsolete tags (user decision 2026-11-09):** `Salmon` once the recipe has `Fish`, `Fusion` when the recipe is not fusion, and a broad `Asian`/`Western` when a country tag of that region is added. The tags in the `protected` list of `config/cuisine_tags.yaml` (`Wild`) are never removed, and each removal is a column in the CSV the user can block. Idempotent. Locked recipes and failures are listed; one failure never stops the run.

**Blocked by:** 25

**Status:** done

**Read first:** tickets 10 and 25, wayfinder 20, `protein_backfill.py`, `Pipeline._choose_tags`, `prompts/extract.md`.

- [x] Part 1 is agreed with the user and recorded in the two config files.
- [x] Table-tested (fake Mealie, fake LLM): fusion gets two cuisines; a vegetarian curry gets a plant protein; a dessert gets no meal tag; a dish can get lunch + dinner; a missing approved tag is created, a non-approved one is not.
- [x] A new recipe always ends with at least one cuisine and a protein where one applies, even when 6 other tags compete.
- [x] `mp tags enrich` dry run writes the CSV and changes nothing in Mealie; `--apply` twice makes no writes the second time.
- [x] `mp doctor` reports approved tags that are missing from Mealie.
- [x] ruff, ruff format, pyright and pytest all pass.

## Comments

- 2026-11-09, part 1 done (config files, wayfinder 20 resolved, `Egg` renamed `Eggs`). In Mealie, with the user's permission, deleted 13 junk tags (8 unused: Chicken Soup With Orzo, Choclate, Fresh Harra Dhanniya, Lemon Chicken Orzo Soup, Lemon Chicken Soup, Salt As Per Taste, Tsp Red Chilli Powder, Tsp Sookha Dhaniya Powder; 5 used by 14 recipes that all keep other tags: Orzo Soup, Rice Paper Hacks, Water As Required, Haldi Powder, Oil) and renamed PIckle to Pickle. `Wild` is protected. Mealie has 1356 recipes, so the backfill is large.
- 2026-11-09, parts 2 and 3 built. ruff, ruff format, pyright and the full pytest pass (1149 tests).
  - **New recipes:** `ExtractedRecipe` has `cuisines`, `meals`, `main_proteins`, restricted by the schema to the approved lists (`extraction_schema`). `Pipeline._choose_tags` adds them outside the 6-tag cap: protein keywords first, then the extraction's own answer; cuisine plus region tags, `Fusion` when the countries share no region; meal tags (none when the recipe is a dessert, drink, snack...). Approved tags missing in Mealie are created; anything else still must exist. Pure logic in `cuisine.py`.
  - **Existing recipes:** `mp tags enrich [--apply] [--limit N] [--refresh]` (`enrich_backfill.py`, prompt `prompts/enrich_tags.md`). `fast` tier (Haiku) in parallel batches of 20 (up to `llm.max_parallel`); recipes with no cuisine are asked again at the `strong` tier. Answers are cached in `reports/enrich_llm_cache.json`, so `--apply` after a dry run asks nothing. Protein keyword rules win over the model. Removes `Salmon` next to `Fish`, a broad `Asian`/`Western` next to a country of that region, `Fusion` on a single-region dish; never `Wild`. CSV `override` column: `block`, `+Tag` (also keeps a tag that would be removed), `-Tag`.
  - `mp doctor` warns about approved tags Mealie does not have yet.
  - Deferred: `mp tags protein` is kept as is (enrich covers it). `Turkish` still gets the `Arabic` region tag, to confirm with the user. The model batches run in parallel, the Mealie PATCHes stay serial.
  - **Manual verification (on the laptop):**
    1. `uv run mp doctor`: the Approved tags line lists the tags that will be created.
    2. `uv run mp tags enrich --limit 50`: nothing changes in Mealie; open `reports/enrich_tags.csv` and check the add and remove columns, especially fusion, lunch vs dinner and vegetarian proteins.
    3. Fix mistakes in the `override` column, then `uv run mp tags enrich --apply --limit 50`, and look at a few recipes in Mealie.
    4. Run without `--limit` (about 70 model calls; the usage governor pauses it at a limit, re-run to continue). Dry run first, then `--apply`.
    5. Upload one new video recipe and check its tags.
- 2026-11-09, first real run. This environment has no `claude` CLI, so Haiku subagents labelled all 1356 recipes (cached in `reports/enrich_llm_cache.json`) and `mp tags enrich --apply` ran from that cache. Two rounds of Sonnet audit subagents (234 then 160 sampled recipes) found 29% then 7.5% questionable. Fixes made because of the first round: the model's protein answer now wins over the keyword rules (they over-tagged Cheese, Eggs, Pork, Beans on ingredients, garnishes and batter), and `Fusion` is never removed automatically. 67 + 12 per-recipe overrides and 11 blocks (placeholder demo recipes) are in `reports/enrich_tags.csv`. Mealie now has 88 tags (25 created). Known gaps: cuisines outside the list (Greek, Peruvian, Polish, Russian, Taiwanese) get no country tag; `Fusion` is sometimes added to single-cuisine fusions like Tex-Mex; Turkish dishes still get the `Arabic` region tag (to confirm with the user).
