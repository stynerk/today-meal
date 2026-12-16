"""Build public recipe searches from known menu names."""

from urllib.parse import urlencode

RECIPE_SEARCH = "https://www.10000recipe.com/recipe/list.html"


def recipe_url(menu: str) -> str:
    return f"{RECIPE_SEARCH}?{urlencode({'q': menu})}"
