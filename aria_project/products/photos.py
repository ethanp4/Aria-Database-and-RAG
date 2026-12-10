"""Which stock photo a product gets: the single source for the seed catalogue (core/seed),
create_sample_data, the fill_product_images command and the cart/checkout fallback.

Product.image is a static path. Every category has one shared photo; a few product types inside a
shared category (gloves, hoods, boots, BCDs and lights filed under a mixed category) have their own.
The type comes from attributes['family'] (e.g. 'grip-3mm-gloves') and the product name, word by
word, so 'hooded wetsuit' stays a wetsuit and 'Lightweight ...' is not a light.
"""
import re

# category name -> its shared photo. The last two are create_sample_data's older category names.
CATEGORY_PHOTOS = {
    'Masks & Snorkels': 'img/photos/mask-snorkel.png',
    'Fins & Boots': 'img/photos/fins.png',
    'Wetsuits & Exposure': 'img/photos/wetsuit.jpg',
    'BCDs': 'img/photos/bcd.jpg',
    'Regulators & Air': 'img/photos/regulator.jpg',
    'Dive Computers & Instruments': 'img/photos/dive-computer.png',
    'Dive Lights': 'img/photos/dive-light.jpg',
    'Accessories & Safety': 'img/photos/accessories.jpg',
    'Buoyancy & Exposure': 'img/photos/wetsuit.jpg',
    'Safety & Surface Gear': 'img/photos/accessories.jpg',
}

# (whole words in the family slug or name, photo); first match wins, before the category photo
TYPE_PHOTOS = (
    ({'glove', 'gloves'}, 'img/photos/gloves.jpg'),
    ({'hood', 'hoods'}, 'img/photos/hood.jpg'),
    ({'boot', 'boots'}, 'img/photos/boots.jpg'),
    ({'bcd', 'bcds', 'compensator'}, 'img/photos/bcd.jpg'),
    ({'light', 'lights', 'torch', 'strobe'}, 'img/photos/dive-light.jpg'),
)

# shown when nothing maps (a category an admin added later); a real photo, never a text tile
DEFAULT_PHOTO = 'img/photos/reef-hero.jpg'

ALL_PHOTOS = frozenset(CATEGORY_PHOTOS.values()) | {photo for _, photo in TYPE_PHOTOS} | {DEFAULT_PHOTO}

_WORD = re.compile(r'[a-z0-9]+')


def _words(*texts):
    words = set()
    for text in texts:
        if isinstance(text, str):
            words.update(_WORD.findall(text.lower()))
    return words


def photo_for(category_name, name='', attributes=None):
    """The photo a product of this category/name/attributes should show, or '' if none maps."""
    family = attributes.get('family') if isinstance(attributes, dict) else None
    words = _words(family, name)
    for keys, photo in TYPE_PHOTOS:
        if words & keys:
            return photo
    return CATEGORY_PHOTOS.get(category_name or '', '')


def product_photo_for(product):
    """photo_for() for a saved Product (reads product.category)."""
    category = product.category
    return photo_for(category.name if category is not None else '', product.name, product.attributes)


def is_replaceable(product):
    """True when product.image is empty or only the shared photo of its category (a borrowed
    stand-in such as gloves showing the wetsuit photo). Any other path was chosen on purpose."""
    if not product.image:
        return True
    category = product.category
    return category is not None and product.image == CATEGORY_PHOTOS.get(category.name)


def display_photo(product):
    """The photo to render: the product's own image, else its mapped photo, else DEFAULT_PHOTO."""
    return product.image or product_photo_for(product) or DEFAULT_PHOTO
