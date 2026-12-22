#!/usr/bin/env python3
"""Regenerate the app's brand images from the ONE logo the firmware ships
(hrpatch/assets/mx5-flex-logo.png). Needs Pillow. Run after the logo changes:

    python3 desktop/scripts/make-brand.py && (cd desktop && npx tauri icon src-tauri/app-icon.png)
"""
import os
from PIL import Image, ImageDraw

here = os.path.dirname(os.path.abspath(__file__))
logo = Image.open(os.path.join(here, "..", "..", "hrpatch", "assets", "mx5-flex-logo.png")).convert("RGBA")
word = logo.crop((0, 40, logo.width, 140))
word = word.crop(word.getbbox())                       # just the red MX5-FLEX wordmark
word.save(os.path.join(here, "..", "ui", "wordmark.png"))

S = 1024
icon = Image.new("RGBA", (S, S), (0, 0, 0, 0))
ImageDraw.Draw(icon).rounded_rectangle((40, 40, S - 40, S - 40), radius=200, fill=(14, 14, 17, 255),
                                       outline=(232, 32, 42, 255), width=14)
w = S - 220
h = int(word.height * w / word.width)
icon.alpha_composite(word.resize((w, h), Image.LANCZOS), ((S - w) // 2, (S - h) // 2))
icon.save(os.path.join(here, "..", "src-tauri", "app-icon.png"))
print("wrote ui/wordmark.png and src-tauri/app-icon.png")
