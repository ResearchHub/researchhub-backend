"""Prompt builder for AI-generated proposal and RFP cover images.

Covers carry no text, so every one reads alike whatever its details: a banner
is an illustration of the research topic, with the organization's logo on the
right when the user uploaded one, and a square icon is one subject that stands
for the topic. Each cover is given an art direction picked at random (a
palette mood, a background, a motif), so generating again for the same details
gives a different cover rather than the same one.
"""

import random

from research_ai.prompts._loader import load_template


class CoverImagePrompts:
    KINDS = {
        "GRANT": "request for proposals",
        "PREREGISTRATION": "research proposal",
    }

    # A logo only ever comes from the user's upload, sent along as a reference
    # image, so the model never invents a logo or borrows another's.
    PLACEMENT_WITH_LOGO = (
        "The illustration fills the left two thirds; the provided logo sits on "
        "the right, vertically centred, with lots of empty space around it."
    )
    PLACEMENT_PLAIN = (
        "The illustration is the banner's one focus, set off-centre, with lots "
        "of empty space around it."
    )

    # The art directions picked from. None names a color: the model chooses
    # them to suit the topic, and the logo when there is one.
    PALETTES = (
        "dark and deep, with a light subject",
        "light and airy, with a dark subject",
        "built around one bold, saturated hue",
        "of warm, earthy tones",
        "of cool, muted tones",
        "of two strongly contrasting hues",
    )
    BACKGROUNDS = (
        "A flat, plain background with the faintest subtle grain.",
        "A background of two flat tones meeting at one clean vertical or "
        "diagonal edge.",
        "A background of one very soft, barely visible gradient.",
        "A flat background with one large, faint shape bleeding off its right edge.",
    )
    MOTIFS = (
        "A few large, simple, softly overlapping geometric shapes that suggest "
        "the topic.",
        "A single bold abstract form inspired by the topic.",
        "A fine pattern of lines or dots that suggests the topic.",
        "A minimal abstract line illustration that suggests the topic.",
        "A bold, simple illustration of an object or creature that stands for "
        "the topic.",
    )

    LOGO_RULE = (
        "- The attached reference image is the organization's logo. Reproduce it "
        "faithfully, with its exact shapes, lettering, colors and proportions; "
        "its own lettering is the only text allowed. Never alter it, and never "
        "draw any other logo, emblem, monogram or crest.\n"
        "- Every part of the logo, its lettering included, must stand out "
        "clearly against what is behind it. The reference shows it on a plain "
        "backing that it stands out against: choose the palette so the area "
        "behind the logo is that color, or contrasts with the logo just as "
        "strongly. No glow, shadow, blur or haze around the logo."
    )
    NO_LOGO_RULE = "- Never draw a logo, emblem, monogram, crest, flag or brand mark."

    # The square icon is one subject, small enough to read at 48 pixels.
    SQUARE_MOTIFS = (
        "A single bold, simple illustration of an object or creature that "
        "stands for the topic.",
        "A single bold abstract form inspired by the topic.",
        "A minimal, iconic line illustration that suggests the topic.",
        "A few large, simple geometric shapes arranged to suggest the topic.",
    )
    SQUARE_BACKGROUNDS = (
        "A flat, plain background.",
        "A background of one very soft, barely visible gradient.",
        "A flat background with one large, faint circle behind the subject.",
    )

    @staticmethod
    def quoted(text: str) -> str:
        """Text safe to put inside the prompt's double quotes, on one line."""
        return " ".join(text.replace('"', "'").split())

    @classmethod
    def build(
        cls,
        *,
        document_type: str,
        title: str,
        topic: str = "",
        has_logo: bool = False,
        rng: random.Random | None = None,
    ) -> str:
        """The prompt for a text-free banner illustrating the topic, its art
        direction picked with ``rng``."""
        rng = rng or random.Random()
        title = cls.quoted(title)
        return load_template("cover_image.txt").format(
            kind=cls.KINDS[document_type],
            topic=cls.quoted(topic) or title,
            title=title,
            motif=rng.choice(cls.MOTIFS),
            placement=cls.PLACEMENT_WITH_LOGO if has_logo else cls.PLACEMENT_PLAIN,
            background=rng.choice(cls.BACKGROUNDS),
            # With a logo, the palette is chosen to suit it instead.
            palette="" if has_logo else f", {rng.choice(cls.PALETTES)}",
            logo_rule=cls.LOGO_RULE if has_logo else cls.NO_LOGO_RULE,
        )

    @classmethod
    def build_square(
        cls,
        *,
        title: str,
        topic: str = "",
        rng: random.Random | None = None,
    ) -> str:
        """The prompt for a square, text-free icon of an RFP, for partner sites
        that show one beside its name, its art direction picked with ``rng``."""
        rng = rng or random.Random()
        title = cls.quoted(title)
        return load_template("cover_image_square.txt").format(
            topic=cls.quoted(topic) or title,
            title=title,
            motif=rng.choice(cls.SQUARE_MOTIFS),
            background=rng.choice(cls.SQUARE_BACKGROUNDS),
            palette=rng.choice(cls.PALETTES),
        )
