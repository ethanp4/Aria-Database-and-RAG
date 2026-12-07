import os
from decimal import Decimal

from django.contrib.auth.hashers import make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import Account, Profile
from orders.models import Carrier
from products.categories import storefront_defaults
from products.models import Category, Product


CATEGORIES = {
    'Masks & Snorkels': 'Masks, snorkels, and accessories for clear underwater vision.',
    'Regulators & Air': 'Breathing regulators, gauges, and cylinder accessories.',
    'Buoyancy & Exposure': 'Buoyancy compensators and thermal protection.',
    'Fins & Boots': 'Fins, boots, and gear for efficient movement in the water.',
    'Dive Computers & Instruments': 'Computers and instruments for dive planning and monitoring.',
    'Safety & Surface Gear': 'Surface signaling, cutting tools, and diver safety equipment.',
}

PRODUCTS = (
    ('MASK-001', 'Low-volume dive mask', 'Masks & Snorkels', 'Low-volume tempered-glass mask with a soft silicone skirt.', '74.95', 18),
    ('MASK-002', 'Wide-view dive mask', 'Masks & Snorkels', 'Wide-angle lens design for an expanded field of view.', '89.50', 11),
    ('MASK-003', 'Frameless travel mask', 'Masks & Snorkels', 'Lightweight frameless mask that packs easily for travel.', '99.00', 7),
    ('SNORK-001', 'Flexible-top snorkel', 'Masks & Snorkels', 'Flexible snorkel with a comfortable silicone mouthpiece.', '34.95', 22),
    ('MASK-004', 'Prescription-ready mask', 'Masks & Snorkels', 'Durable mask designed to accept compatible prescription lenses.', '119.00', 5),
    ('REG-001', 'Balanced diaphragm first stage', 'Regulators & Air', 'Environmentally sealed first stage for cold-water diving.', '429.00', 6),
    ('REG-002', 'Adjustable second stage', 'Regulators & Air', 'Compact second stage with user-adjustable breathing resistance.', '289.95', 9),
    ('REG-003', 'Alternate air source', 'Regulators & Air', 'High-visibility alternate second stage for buddy breathing.', '159.00', 13),
    ('GAUGE-001', 'Compact pressure gauge', 'Regulators & Air', 'Easy-to-read analog submersible pressure gauge.', '109.50', 8),
    ('HOSE-001', 'Braided regulator hose', 'Regulators & Air', 'Flexible high-pressure hose for compatible dive regulators.', '64.95', 15),
    ('BCD-001', 'Back-inflate buoyancy compensator', 'Buoyancy & Exposure', 'Streamlined back-inflate BCD with integrated weight pockets.', '649.00', 4),
    ('BCD-002', 'Travel buoyancy compensator', 'Buoyancy & Exposure', 'Lightweight travel BCD with fold-flat construction.', '529.00', 6),
    ('SUIT-001', '3 mm full wetsuit', 'Buoyancy & Exposure', 'Stretch neoprene full suit for warm-water diving.', '279.95', 10),
    ('SUIT-002', '5 mm hooded wetsuit', 'Buoyancy & Exposure', 'Thermal full suit with an integrated hood for cooler water.', '459.00', 3),
    ('GLOVE-001', 'Neoprene dive gloves', 'Buoyancy & Exposure', 'Textured neoprene gloves for warmth and grip.', '59.95', 16),
    ('FIN-001', 'Open-heel paddle fins', 'Fins & Boots', 'Responsive paddle fins for travel and recreational diving.', '189.00', 12),
    ('FIN-002', 'Split-blade open-heel fins', 'Fins & Boots', 'Efficient split-blade fins with adjustable spring straps.', '219.95', 8),
    ('FIN-003', 'Full-foot snorkeling fins', 'Fins & Boots', 'Comfortable full-foot fins for snorkeling and warm-water use.', '99.00', 14),
    ('BOOT-001', '5 mm neoprene dive boots', 'Fins & Boots', 'Reinforced-sole boots for shore entries and cold water.', '89.95', 9),
    ('FIN-004', 'Compact travel fins', 'Fins & Boots', 'Short-blade fins that fit easily into a travel bag.', '129.00', 5),
    ('COMP-001', 'Wrist dive computer', 'Dive Computers & Instruments', 'Nitrox-capable wrist computer with a clear high-contrast display.', '389.00', 7),
    ('COMP-002', 'Air-integrated dive computer', 'Dive Computers & Instruments', 'Wireless air integration with customizable dive alarms.', '849.00', 2),
    ('COMP-003', 'Console dive computer', 'Dive Computers & Instruments', 'Rugged console computer with compass and pressure gauge.', '579.00', 4),
    ('COMP-004', 'Wrist compass', 'Dive Computers & Instruments', 'Luminous underwater compass with a rotating bezel.', '119.95', 10),
    ('COMP-005', 'Depth and timing gauge', 'Dive Computers & Instruments', 'Simple analog depth gauge and elapsed-time instrument.', '149.00', 6),
    ('SMB-001', 'Surface marker buoy', 'Safety & Surface Gear', 'Bright delayed surface marker buoy with an oral inflator.', '79.95', 20),
    ('REEL-001', 'Finger spool with line', 'Safety & Surface Gear', 'Compact line spool for deploying a surface marker buoy.', '39.00', 17),
    ('CUT-001', 'Stainless dive knife', 'Safety & Surface Gear', 'Corrosion-resistant line-cutting knife with a secure sheath.', '69.95', 8),
    ('WHISTLE-001', 'Waterproof signal whistle', 'Safety & Surface Gear', 'Compact high-volume whistle for surface signaling.', '12.50', 30),
    ('LIGHT-001', 'Rechargeable dive torch', 'Safety & Surface Gear', 'Rechargeable primary light with multiple brightness settings.', '159.00', 5),
)

PRODUCT_FAMILIES = (
    ('MASK', 'Low-volume dive mask', 'Masks & Snorkels', 'Tempered-glass lens with a soft silicone skirt.', '74.95'),
    ('SNORK', 'Purge snorkel', 'Masks & Snorkels', 'Comfortable mouthpiece and a streamlined purge valve.', '39.95'),
    ('REG1', 'Balanced regulator first stage', 'Regulators & Air', 'Reliable first stage for recreational and technical diving.', '429.00'),
    ('REG2', 'Adjustable regulator second stage', 'Regulators & Air', 'Smooth breathing performance with adjustable resistance.', '289.95'),
    ('BCD', 'Back-inflate buoyancy compensator', 'Buoyancy & Exposure', 'Stable buoyancy control with integrated weight pockets.', '649.00'),
    ('WET', 'Full-length neoprene wetsuit', 'Buoyancy & Exposure', 'Flexible thermal protection for scuba and watersports.', '279.95'),
    ('HOOD', 'Neoprene dive hood', 'Buoyancy & Exposure', 'Thermal hood with a comfortable face seal.', '69.95'),
    ('GLOVE', 'Neoprene dive gloves', 'Buoyancy & Exposure', 'Textured palms for warmth and grip underwater.', '59.95'),
    ('FIN', 'Open-heel paddle fins', 'Fins & Boots', 'Powerful blade with an adjustable foot pocket.', '189.00'),
    ('BOOT', 'Neoprene dive boots', 'Fins & Boots', 'Reinforced sole for shore entries and rocky surfaces.', '89.95'),
    ('COMP', 'Wrist dive computer', 'Dive Computers & Instruments', 'Clear display with air and nitrox dive modes.', '389.00'),
    ('AICOMP', 'Air-integrated dive computer', 'Dive Computers & Instruments', 'Wireless tank-pressure monitoring and dive alarms.', '849.00'),
    ('COMPASS', 'Underwater compass', 'Dive Computers & Instruments', 'Luminous dial and rotating bezel for navigation.', '119.95'),
    ('SMB', 'Surface marker buoy', 'Safety & Surface Gear', 'High-visibility buoy for signaling your position.', '79.95'),
    ('REEL', 'Dive reel with line', 'Safety & Surface Gear', 'Corrosion-resistant reel for marker buoy deployment.', '69.95'),
    ('CUTTER', 'Dive line cutter', 'Safety & Surface Gear', 'Compact corrosion-resistant cutter with a secure sheath.', '49.95'),
    ('LIGHT', 'Rechargeable dive torch', 'Safety & Surface Gear', 'Sealed underwater light with adjustable brightness.', '159.00'),
)

PRODUCT_VARIANTS = (
    ('Recreational', 'Designed for everyday recreational dives.'),
    ('Travel', 'A portable design for dive trips and travel.'),
    ('Professional', 'Durable construction for frequent use.'),
    ('Cold-water', 'Configured for demanding cold-water conditions.'),
    ('Warm-water', 'A streamlined option for warm-water diving.'),
    ('Compact', 'Space-saving design that is easy to pack.'),
    ('Expedition', 'Built for extended dive trips and exploration.'),
    ('Lightweight', 'Lightweight construction for comfortable carrying.'),
    ('Technical', 'Feature-rich equipment for experienced divers.'),
    ('Deluxe', 'Enhanced materials and comfort-focused details.'),
)

CARRIERS = ('Canada Post', 'Purolator', 'UPS', 'FedEx')

# product photos (static paths, downloaded from the Figma file) by SKU prefix
PHOTOS = (
    (('MASK-', 'SNORK-', 'GEN-MASK-', 'GEN-SNORK-'), 'img/photos/mask-snorkel.png'),
    (('FIN-', 'GEN-FIN-'), 'img/photos/fins.png'),
    (('COMP-001', 'COMP-002', 'COMP-003', 'GEN-COMP-', 'GEN-AICOMP-'), 'img/photos/dive-computer.png'),
    (('SUIT-', 'GEN-WET-', 'WET7-', 'WET5-'), 'img/photos/wetsuit.jpg'),
    (('LIGHT-', 'GEN-LIGHT-'), 'img/photos/dive-light.jpg'),
)

FIN_SIZES = [
    {'size': 'S', 'eu': '36-38', 'us': '4-6'},
    {'size': 'M', 'eu': '39-41', 'us': '6.5-8.5'},
    {'size': 'L', 'eu': '42-44', 'us': '9-11'},
    {'size': 'XL', 'eu': '45-47', 'us': '11.5-13'},
]
SUIT_SIZES = [
    {'size': 'S', 'height_cm': '160-168', 'chest_cm': '88-94'},
    {'size': 'M', 'height_cm': '168-176', 'chest_cm': '94-100'},
    {'size': 'L', 'height_cm': '176-184', 'chest_cm': '100-106'},
    {'size': 'XL', 'height_cm': '184-192', 'chest_cm': '106-112'},
]

# Sized product families for Ask Aria (assistant/catalogue.py documents the convention): one SKU
# per size, sharing attributes['family'] and the same size chart; attributes['size'] is the row.
WETSUIT_CHART = [
    {'size': 'S', 'height_cm': '164-172', 'weight_kg': '55-65', 'chest_cm': '86-91', 'waist_cm': '71-76'},
    {'size': 'M', 'height_cm': '170-178', 'weight_kg': '65-75', 'chest_cm': '91-96', 'waist_cm': '76-81'},
    {'size': 'MT', 'height_cm': '175-183', 'weight_kg': '70-80', 'chest_cm': '96-101', 'waist_cm': '81-86'},
    {'size': 'L', 'height_cm': '178-186', 'weight_kg': '80-90', 'chest_cm': '101-106', 'waist_cm': '86-91'},
    {'size': 'XL', 'height_cm': '183-191', 'weight_kg': '90-100', 'chest_cm': '106-111', 'waist_cm': '91-96'},
]
BCD_CHART = [
    {'size': 'XS', 'chest_cm': '76-86', 'height_cm': '150-162'},
    {'size': 'S', 'chest_cm': '86-96', 'height_cm': '158-170'},
    {'size': 'M', 'chest_cm': '96-106', 'height_cm': '168-180'},
    {'size': 'L', 'chest_cm': '106-116', 'height_cm': '178-190'},
    {'size': 'XL', 'chest_cm': '116-126', 'height_cm': '186-198'},
]
# (sku prefix, family slug, name, category, description, price, chart, {size: stock}, attributes)
SIZED_FAMILIES = (
    ('WET7-PAC', 'pacific-7mm-wetsuit', 'Pacific 7 mm wetsuit', 'Buoyancy & Exposure',
     'Cold-water 7 mm full suit with sealed seams and a back zip.', '459.00', WETSUIT_CHART,
     {'S': 4, 'M': 7, 'MT': 6, 'L': 5, 'XL': 2},
     {'thickness_mm': 7, 'material': 'neoprene', 'zip': 'back zip'}),
    ('WET5-CST', 'coastal-5mm-wetsuit', 'Coastal 5 mm wetsuit', 'Buoyancy & Exposure',
     'Stretch 5 mm full suit for cool coastal water.', '389.00', WETSUIT_CHART,
     {'S': 6, 'M': 8, 'MT': 3, 'L': 6, 'XL': 0},
     {'thickness_mm': 5, 'material': 'stretch neoprene', 'zip': 'chest zip'}),
    ('BCD-REEF', 'reef-jacket-bcd', 'Reef jacket BCD', 'Buoyancy & Exposure',
     'Jacket-style BCD with integrated weight pockets and a single cam band.', '649.00', BCD_CHART,
     {'XS': 2, 'S': 5, 'M': 6, 'L': 4, 'XL': 3},
     {'inflator_fitting': 'standard', 'tank_mount': 'single', 'weight_pockets': 'integrated'}),
)
# compatibility facts read by Ask Aria (gear-compatibility.md rules), by SKU
SKU_ATTRIBUTES = {
    'REG-001': {'connection': 'DIN', 'stage': 'first stage'},
    'REG-004': {'connection': 'yoke', 'stage': 'first stage'},
    'HOSE-002': {'inflator_fitting': 'standard', 'hose': 'low-pressure inflator'},
    'BCD-001': {'inflator_fitting': 'standard', 'tank_mount': 'single'},
    'BCD-002': {'inflator_fitting': 'standard', 'tank_mount': 'single'},
}
EXTRA_PRODUCTS = (
    ('REG-004', 'Yoke regulator first stage', 'Regulators & Air', 'Yoke (INT) first stage for rental and resort tanks.', '349.00', 8),
    ('HOSE-002', 'Low-pressure inflator hose', 'Regulators & Air', 'Standard quick-disconnect inflator hose for BCDs.', '29.95', 14),
)


def sized_products():
    """Rows (sku, name, category, description, price, stock, extras) for SIZED_FAMILIES."""
    rows = []
    for prefix, slug, name, category, description, price, chart, stock_by_size, attributes in SIZED_FAMILIES:
        for row in chart:
            size = row['size']
            rows.append((f'{prefix}-{size}', f'{name} — {size}', category, description, price,
                         stock_by_size[size], {'size_chart': chart,
                                               'attributes': {'family': slug, 'size': size, **attributes}}))
    return rows


def photo_for(sku):
    for prefixes, image in PHOTOS:
        if sku.startswith(prefixes):
            return image
    return ''


# catalogue extras for the storefront: photo, size chart, a few attributes
def catalogue_extras(sku):
    extras = {'image': photo_for(sku)}
    if sku.startswith(('FIN-', 'GEN-FIN-')):
        extras['size_chart'] = FIN_SIZES
        extras['attributes'] = {'fitting': 'open heel', 'blade': 'paddle'}
    elif sku.startswith(('SUIT-', 'GEN-WET-')):
        extras['size_chart'] = SUIT_SIZES
        extras['attributes'] = {'material': 'stretch neoprene', 'zip': 'back zip'}
        if sku == 'SUIT-001':
            extras['attributes']['thickness_mm'] = 3
        elif sku == 'SUIT-002':
            extras['attributes']['thickness_mm'] = 5
    elif sku.startswith(('COMP-001', 'COMP-002', 'COMP-003', 'GEN-COMP-', 'GEN-AICOMP-')):
        extras['attributes'] = {'modes': 'air and nitrox', 'depth_rating': '100 m'}
    if sku in SKU_ATTRIBUTES:
        extras['attributes'] = dict(SKU_ATTRIBUTES[sku])
    return extras

SAMPLE_ACCOUNTS = (
    ('reef_ranger', 'Avery', 'Morgan', 'avery.morgan@example.test', '555-0101'),
    ('coral_current', 'Jordan', 'Lee', 'jordan.lee@example.test', '555-0102'),
    ('blue_depths', 'Taylor', 'Kim', 'taylor.kim@example.test', '555-0103'),
    ('kelp_explorer', 'Riley', 'Patel', 'riley.patel@example.test', '555-0104'),
    ('tideline_trek', 'Casey', 'Nguyen', 'casey.nguyen@example.test', '555-0105'),
    ('nautical_nora', 'Nora', 'Bennett', 'nora.bennett@example.test', '555-0106'),
    ('scuba_sam', 'Sam', 'Rivera', 'sam.rivera@example.test', '555-0107'),
    ('ocean_orbit', 'Jamie', 'Wilson', 'jamie.wilson@example.test', '555-0108'),
    ('deep_blue_dev', 'Alex', 'Chen', 'alex.chen@example.test', '555-0109'),
    ('dive_admin', 'Morgan', 'Reed', 'morgan.reed@example.test', '555-0110'),
)


class Command(BaseCommand):
    help = 'Create repeatable sample accounts, profiles, categories, and dive products.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--password',
            default=os.environ.get('SAMPLE_ACCOUNT_PASSWORD', ''),
            help=(
                'Password for newly created sample customer accounts (development only). '
                'Defaults to SAMPLE_ACCOUNT_PASSWORD from the .env file.'
            ),
        )
        parser.add_argument(
            '--staff-password',
            default=os.environ.get('SAMPLE_STAFF_PASSWORD', ''),
            help=(
                'Required: password for the sample admin (and any staff) account. Must differ from '
                '--password and pass the password validators. Defaults to SAMPLE_STAFF_PASSWORD.'
            ),
        )

    @staticmethod
    def _check_passwords(options):
        # as in seed_business: staff and admin accounts never share the customers' password
        if not options['password']:
            raise CommandError('Set --password or SAMPLE_ACCOUNT_PASSWORD (development password).')
        if not options['staff_password']:
            raise CommandError("Set --staff-password or SAMPLE_STAFF_PASSWORD: staff and admin accounts "
                               "never share the customers' password.")
        if options['staff_password'] == options['password']:
            raise CommandError('--staff-password must differ from --password.')
        try:
            validate_password(options['staff_password'])
        except ValidationError as error:
            raise CommandError('--staff-password is too weak: ' + ' '.join(error.messages))

    @transaction.atomic
    def handle(self, *args, **options):
        self._check_passwords(options)
        password_hash = make_password(options['password'])
        staff_password_hash = make_password(options['staff_password'])
        created_accounts = 0
        created_profiles = 0

        for index, (username, first_name, last_name, email, phone) in enumerate(SAMPLE_ACCOUNTS):
            role = 'admin' if index == len(SAMPLE_ACCOUNTS) - 1 else 'user'
            account, was_created = Account.objects.get_or_create(
                username=username,
                defaults={
                    'password_hash': staff_password_hash if role == 'admin' else password_hash,
                    'account_type': role,
                },
            )
            created_accounts += was_created
            _, profile_created = Profile.objects.get_or_create(
                account=account,
                defaults={
                    'first_name': first_name,
                    'last_name': last_name,
                    'email': email,
                    # synthetic addresses, treated as verified so the demo sends order emails
                    'email_verified_at': timezone.now(),
                    'phone': phone,
                },
            )
            created_profiles += profile_created

        for carrier_name in CARRIERS:
            Carrier.objects.get_or_create(
                name=carrier_name,
                defaults={'tracking_url_template': 'https://example.com/track/{tracking_number}'},
            )

        categories = {}
        created_categories = 0
        for name, description in CATEGORIES.items():
            categories[name], was_created = Category.objects.get_or_create(
                name=name,
                defaults={'description': description, **storefront_defaults(name)},
            )
            created_categories += was_created

        product_data = list(PRODUCTS) + list(EXTRA_PRODUCTS)
        for family_code, name, category_name, description, base_price in PRODUCT_FAMILIES:
            for variant_index, (variant_name, variant_description) in enumerate(
                PRODUCT_VARIANTS,
                1,
            ):
                price = Decimal(base_price) * (
                    Decimal('1') + Decimal(variant_index - 1) / 40
                )
                price = price.quantize(Decimal('0.01'))
                product_data.append((
                    f'GEN-{family_code}-{variant_index:02d}',
                    f'{variant_name} {name}',
                    category_name,
                    f'{description} {variant_description}',
                    str(price),
                    4 + (variant_index % 17),
                ))

        product_data = [row + ({},) for row in product_data] + sized_products()
        created_products = 0
        for sku, name, category_name, description, price, stock, sized in product_data:
            extras = {**catalogue_extras(sku), **sized}
            product, was_created = Product.objects.get_or_create(
                sku=sku,
                defaults={
                    'name': name,
                    'description': description,
                    'category': categories[category_name],
                    'unit_price': Decimal(price),
                    'currency': 'CAD',
                    'stock_quantity': stock,
                    'reorder_level': 5,
                    **extras,
                },
            )
            created_products += was_created
            # older seeds have no photos yet; never overwrite a photo an admin chose
            if not was_created and not product.image and extras['image']:
                Product.objects.filter(pk=product.pk).update(**extras)
            # older seeds have no Ask Aria attributes; never overwrite attributes an admin set
            elif not was_created and not product.attributes and extras.get('attributes'):
                Product.objects.filter(pk=product.pk).update(attributes=extras['attributes'])

        self.stdout.write(self.style.SUCCESS(
            'Sample data ready: '
            f'{created_accounts} accounts, {created_profiles} profiles, '
            f'{created_categories} categories, {created_products} products created.'
        ))
        self.stdout.write(
            'New sample customers use --password (SAMPLE_ACCOUNT_PASSWORD); the sample admin uses '
            '--staff-password (SAMPLE_STAFF_PASSWORD). These credentials are for development only.'
        )
