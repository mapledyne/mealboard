# Mealboard Recipe Exporter
This script goes to your [Mealboard](http://mealboard.com) account and downloads all of the recipes. Mealboard has switched to storing and returning the recipes as JSON, so we're just leaving them as-is in that format for now.

## Setup
From PowerShell on Windows:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Then fill in your values in `.env`.

## Usage
This script looks for these environment variables, which can be set in `.env`:

* `MEALBOARD_USERNAME` and `MEALBOARD_PASSWORD`: these should match what you use for Mealboard to sync.
* `MEALBOARD_BASE_URL` (optional): the API server address.

The `--username`, `--password` and `--base_url` command line arguments override them.

Run the file:

`python3 mealboard.py`

This will download all of the recipes from Mealboard's website as json, leaving the converted files in the recipes folder.

Later runs only download recipes that are new or have changed since the last run. Mealboard doesn't provide a modified date, so changes are detected from its recipe list, which covers the name, source, photo, rating, meal type and ingredient names. Edits to anything else, such as directions, notes or ingredient amounts, aren't noticed. To download everything again, run:

`python3 mealboard.py --full`

Recipes deleted or renamed in Mealboard keep their old files in the recipes folder.

### Photos
Recipe photos are saved in `recipes/images`. Each recipe's JSON file gets a `photo.localPath` value, which is the photo's path relative to that JSON file.

Photos are only downloaded when they're missing or their link has changed. Broken links are listed at the end of the run and tried again after a week, or sooner with `--full`. To skip photos, use `--no-images`.

### Meal plan and recipe summary
Each run also writes two CSV files, which open directly in Excel:

* `mealplan/mealplan.csv`: your whole meal calendar, with one row per item.
* `mealplan/recipes.csv`: one row per recipe currently in Mealboard, with its categories, rating, times, servings and ingredient names. Blank ratings, times and servings mean Mealboard has no value.

Both files are overwritten each run, so don't keep your own edits in them. If the meal calendar can't be downloaded, the existing `mealplan.csv` is kept. Close the files in Excel before running, or they can't be updated.

The run also lists planned recipes that don't match a current recipe, which usually means the recipe was renamed or deleted.

### Meal planning brief
Each run also writes `mealplan/brief.md`, a short summary for an AI to plan meals from. The brief is based on the day it's written, so to refresh it from the saved CSV files without logging in or downloading anything, run:

`python3 mealboard.py --plan-brief`

The brief covers what's already planned, recent meals, weekday and category patterns, favorites that are due again, a few forgotten favorites, seasonal recipes, common pairings and untried recipes. Its lists are shortened if needed to stay under about 5,000 tokens.

### Recipes to check
Each run ends with a list of saved recipes that may need fixing in Mealboard: garbled characters, directions that may have been cut off (8000 characters or more), missing directions or ingredients, unreadable files and leftover HTML code. It covers every recipe currently in Mealboard, even when there's nothing new to download. This is only a report, so no recipes are changed or skipped.

### Warnings:
This doesn't well handle unexpected situations yet. Feel free to fix and make a PR for it, or I'll get to it eventually. For now:

* Supports Python 3 only
