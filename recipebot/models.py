"""Pydantic models: Gemini output (Extraction) and the stored record (Recipe)."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Field order here is the key order written to recipes.json.
RECIPE_FIELDS = (
    "name", "cuisine", "type", "time", "ingredients", "steps", "url", "author", "source",
    "needs_review", "added", "servings", "prep_time", "cook_time", "image", "cover", "deleted",
)
# Fields added after the first version: records without them get these defaults on load.
FIELD_DEFAULTS = {
    "author": "", "source": "", "servings": "", "prep_time": "", "cook_time": "", "image": "", "cover": "", "deleted": "",
}
# A photo saved with the site by recipebot/covers.py: covers/<recipe id>.jpg.
COVER_PATH = r"covers/[A-Za-z0-9_-]{1,80}\.jpg"
# Post or page the recipe was added from: an Instagram post, a TikTok video or a web page,
# always in the canonical form of recipebot/urlnorm.py.
URL_PATTERN = (
    r"^(https://www\.instagram\.com/p/[A-Za-z0-9_-]{5,}/"
    r"|https://www\.tiktok\.com/@[A-Za-z0-9._]{0,30}/video/\d{6,25}"
    r"|https?://[^\s/?#]+\.[^\s/?#]+(?:/\S*)?)$"
)


class Extraction(BaseModel):
    """Structured output requested from Gemini (also used as the response schema)."""

    is_recipe: bool = Field(description="False only if the post has no ingredients and no method.")
    name: str = Field(description="Short descriptive English name, Title Case.")
    cuisine: str = Field(description="Cuisine, Title Case, singular. Reuse an existing value if one fits.")
    type: str = Field(description="Recipe type, Title Case, singular. Reuse an existing value if one fits.")
    time: str = Field(description='Total time, e.g. "25 min", "1 h 15 min", "20 min + 24 h".')
    ingredients: list[str] = Field(description="One ingredient per item, quantity first.")
    steps: list[str] = Field(description="One action per item, in order, no numbering.")
    caption_has_ingredients: bool = Field(description="True if the caption text itself lists the ingredients.")
    caption_has_steps: bool = Field(description="True if the caption text itself describes the method.")
    needs_review: bool = Field(description="True only if the recipe is not usable as is.")
    review_reason: str = Field(description="Short reason when needs_review is true, else empty.")


class CoverCheck(BaseModel):
    """Gemini's look at a post's cover photo (covers.py): is the dish shown, and where."""

    food_visible: bool = Field(description="True if the finished dish (or the food being made) is clearly "
                               "visible and recognisable, large enough to fill a small square tile.")
    reason: str = Field(description="A few words on what the photo shows, e.g. 'bowl of curry', "
                        "'creator's face', 'title card'.")
    box: list[int] = Field(description="Box around the food: [ymin, xmin, ymax, xmax], each 0-1000. "
                           "[0, 0, 1000, 1000] when no food is visible.")


class Recipe(BaseModel):
    """One entry of recipes.json. No extra fields are allowed."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1)
    cuisine: str = Field(min_length=1)
    type: str = Field(min_length=1)
    time: str
    ingredients: list[str] = Field(min_length=1)
    steps: list[str] = Field(min_length=1)
    url: str = Field(max_length=500, pattern=URL_PATTERN)
    # Instagram or TikTok username of the creator, without "@". Empty when unknown.
    author: str = Field(default="", pattern=r"^([A-Za-z0-9._]{1,30})?$")
    # Web page the recipe was taken from (creator's site, blog). Empty when it came from Instagram.
    source: str = Field(default="", max_length=500, pattern=r"^(https?://\S+)?$")
    needs_review: bool
    added: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    # From structured recipe data (schema.org) when the page has it, else empty.
    servings: str = Field(default="", max_length=60)
    prep_time: str = Field(default="", max_length=40)
    cook_time: str = Field(default="", max_length=40)
    # Picture of the dish: from the recipe's web page (https link), or the post's cover photo saved
    # with the site (covers/<id>.jpg, see covers.py). Empty when unknown.
    image: str = Field(default="", max_length=500, pattern=r"^(https://\S+|" + COVER_PATH + r")?$")
    # "colour": show the generated colour cover instead of the photo (the photo did not show the
    # food, or it was chosen on the site). Empty: the photo when there is one.
    cover: str = Field(default="", pattern=r"^(colour)?$")
    # Date the recipe was deleted ("soft delete": hidden on the site, can be restored). Empty = active.
    deleted: str = Field(default="", pattern=r"^(\d{4}-\d{2}-\d{2})?$")

    @field_validator("ingredients", "steps")
    @classmethod
    def _non_empty_items(cls, v: list[str]) -> list[str]:
        items = [s.strip() for s in v if s and s.strip()]
        if not items:
            raise ValueError("must contain at least one non-empty item")
        return items

    def to_json(self) -> dict:
        data = self.model_dump()
        return {k: data[k] for k in RECIPE_FIELDS}
