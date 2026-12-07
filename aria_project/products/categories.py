"""Storefront order and short menu labels for the seeded category names (Figma D-00 header:
"Masks & snorkels", "Fins", "Wetsuits", "Dive computers", "Lights").

Used by the seed commands; migration 0008 copies the same values onto existing rows. Admins can
change both on the category form.
"""

# categories in the storefront header, landing "Shop by category" and landing footer (one row)
NAV_CATEGORIES = 6

# category name -> (display order, short label)
STOREFRONT = {
    'Masks & Snorkels': (1, 'Masks & snorkels'),
    'Fins & Boots': (2, 'Fins'),
    'Wetsuits & Exposure': (3, 'Wetsuits'),
    'Buoyancy & Exposure': (3, 'Buoyancy'),  # create_sample_data
    'Dive Computers & Instruments': (4, 'Dive computers'),
    'Dive Lights': (5, 'Lights'),
    'BCDs': (6, 'BCDs'),
    'Regulators & Air': (7, 'Regulators'),
    'Accessories & Safety': (8, 'Accessories'),
    'Safety & Surface Gear': (8, 'Safety'),  # create_sample_data
}


def storefront_defaults(name):
    """get_or_create defaults for a seeded category: {'position': ..., 'nav_label': ...} or {}."""
    if name not in STOREFRONT:
        return {}
    position, label = STOREFRONT[name]
    return {'position': position, 'nav_label': label}
