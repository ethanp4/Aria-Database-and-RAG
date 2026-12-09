"""The seed_business catalogue: 8 categories, ~150 SKUs.

Sized product lines follow the Ask Aria convention (assistant/catalogue.py, ruling R8): one SKU
per size, attributes['family'] shared by every size, attributes['size'] = the size_chart row,
the same size_chart on every SKU of the family. Compatibility attributes: connection (DIN/yoke),
inflator_fitting (standard/proprietary), tank_mount (single/twin), thickness_mm.

Each product carries `popularity` (relative demand) and `season` ('summer' sells more in the
northern summer, 'cold' in autumn/winter, None flat); both are used only by the generator.
"""
from dataclasses import dataclass, field

from products.photos import CATEGORY_PHOTOS

# (name, description, shared photo); photos come from products/photos.py, which also gives gloves,
# hoods and boots their own photo inside a shared category (generate.py uses photo_for)
_CATEGORY_TEXT = (
    ('Masks & Snorkels', 'Masks, snorkels and sets for clear underwater vision.'),
    ('Fins & Boots', 'Open-heel and full-foot fins, dive boots and fin accessories.'),
    ('Wetsuits & Exposure', 'Wetsuits, hoods and gloves for every water temperature.'),
    ('BCDs', 'Jacket, back-inflate, travel and wing buoyancy compensators.'),
    ('Regulators & Air', 'First and second stages, alternates, gauges and hoses.'),
    ('Dive Computers & Instruments', 'Dive computers, transmitters, compasses and gauges.'),
    ('Dive Lights', 'Primary, backup and video lights for night and cave diving.'),
    ('Accessories & Safety', 'Surface marker buoys, reels, cutters, bags and spares.'),
)
CATEGORIES = tuple((name, description, CATEGORY_PHOTOS[name]) for name, description in _CATEGORY_TEXT)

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
FIN_CHART = [
    {'size': 'S', 'eu': '36-38', 'us': '4-6'},
    {'size': 'M', 'eu': '39-41', 'us': '6.5-8.5'},
    {'size': 'L', 'eu': '42-44', 'us': '9-11'},
    {'size': 'XL', 'eu': '45-47', 'us': '11.5-13'},
]
BOOT_CHART = [
    {'size': 'S', 'eu': '37-38', 'us': '5-6'},
    {'size': 'M', 'eu': '39-40', 'us': '7-8'},
    {'size': 'L', 'eu': '41-42', 'us': '9-10'},
    {'size': 'XL', 'eu': '43-44', 'us': '11-12'},
    {'size': 'XXL', 'eu': '45-46', 'us': '13-14'},
]
HOOD_CHART = [
    {'size': 'S', 'head_circumference_cm': '54-56'},
    {'size': 'M', 'head_circumference_cm': '56-58'},
    {'size': 'L', 'head_circumference_cm': '58-61'},
]
GLOVE_CHART = [
    {'size': 'S', 'hand_circumference_cm': '18-20'},
    {'size': 'M', 'hand_circumference_cm': '20-22'},
    {'size': 'L', 'hand_circumference_cm': '22-24'},
    {'size': 'XL', 'hand_circumference_cm': '24-26'},
]
# share of buyers per size label (wetsuits/BCDs/fins/boots/hoods/gloves)
SIZE_DEMAND = {'XS': 0.5, 'S': 1.6, 'M': 2.6, 'MT': 1.2, 'L': 2.2, 'XL': 1.1, 'XXL': 0.4}


@dataclass
class ProductDef:
    sku: str
    name: str
    category: str
    description: str
    price: str
    popularity: float
    season: str | None = None
    attributes: dict = field(default_factory=dict)
    size_chart: list | None = None


# (sku, name, category, description, price, popularity, season, attributes)
SINGLE = (
    # Masks & Snorkels
    ('MSK-LV1', 'Low-volume dive mask', 'Masks & Snorkels', 'Tempered-glass twin lens with a soft silicone skirt.', '74.95', 3.0, 'summer', {'lens': 'twin', 'skirt': 'silicone'}),
    ('MSK-WV1', 'Wide-view dive mask', 'Masks & Snorkels', 'Single wide lens for an expanded field of view.', '89.50', 2.4, 'summer', {'lens': 'single'}),
    ('MSK-FRL', 'Frameless travel mask', 'Masks & Snorkels', 'Frameless low-profile mask that packs flat.', '99.00', 2.0, 'summer', {'lens': 'single'}),
    ('MSK-RX1', 'Prescription-ready dive mask', 'Masks & Snorkels', 'Twin lens that accepts corrective lenses.', '119.00', 1.0, None, {'lens': 'twin'}),
    ('MSK-PAN', 'Panoramic side-window mask', 'Masks & Snorkels', 'Side windows for peripheral vision.', '109.00', 1.1, 'summer', {'lens': 'four window'}),
    ('MSK-KID', 'Junior snorkel mask', 'Masks & Snorkels', 'Small-fit mask for younger snorkellers.', '44.95', 1.6, 'summer', {'fit': 'junior'}),
    ('MSK-PRO', 'Pro freediving mask', 'Masks & Snorkels', 'Ultra-low-volume mask for freedivers.', '129.00', 0.8, None, {'lens': 'twin'}),
    ('MSK-CLR', 'Clear-skirt reef mask', 'Masks & Snorkels', 'Clear skirt for a bright view on shallow reefs.', '64.95', 1.7, 'summer', {'skirt': 'clear silicone'}),
    ('SNK-FLX', 'Flexible-top snorkel', 'Masks & Snorkels', 'Flexible snorkel with a comfortable mouthpiece.', '34.95', 2.6, 'summer', {}),
    ('SNK-DRY', 'Dry-top snorkel', 'Masks & Snorkels', 'Float valve closes the top when you dive under.', '49.95', 2.2, 'summer', {}),
    ('SNK-PRG', 'Purge-valve snorkel', 'Masks & Snorkels', 'Self-draining purge valve below the mouthpiece.', '39.95', 1.8, 'summer', {}),
    ('SNK-FRE', 'Freediving snorkel', 'Masks & Snorkels', 'Simple open-top J snorkel for freediving.', '24.95', 0.9, None, {}),
    ('SNK-KID', 'Junior snorkel', 'Masks & Snorkels', 'Short barrel snorkel sized for children.', '19.95', 1.2, 'summer', {'fit': 'junior'}),
    ('SET-RF1', 'Reef mask and snorkel set', 'Masks & Snorkels', 'Low-volume mask with a dry-top snorkel.', '99.95', 2.8, 'summer', {}),
    ('SET-TRV', 'Travel mask and snorkel set', 'Masks & Snorkels', 'Frameless mask, folding snorkel and mesh pouch.', '119.95', 1.9, 'summer', {}),
    ('SET-KID', 'Junior mask and snorkel set', 'Masks & Snorkels', 'Small-fit mask and junior snorkel.', '54.95', 1.5, 'summer', {'fit': 'junior'}),
    # BCDs (unsized ones)
    ('BCD-WNG', 'Tech wing buoyancy compensator', 'BCDs', 'Backplate and 40 lb donut wing for doubles.', '799.00', 0.5, None,
     {'inflator_fitting': 'standard', 'tank_mount': 'twin'}),
    ('BCD-SDM', 'Sidemount buoyancy compensator', 'BCDs', 'Low-profile sidemount harness and bladder.', '849.00', 0.3, None,
     {'inflator_fitting': 'standard', 'tank_mount': 'twin'}),
    ('BCD-TRV', 'Fold-flat travel BCD', 'BCDs', 'Lightweight back-inflate BCD that folds flat.', '529.00', 0.9, 'summer',
     {'inflator_fitting': 'proprietary', 'tank_mount': 'single'}),
    # Regulators & Air
    ('REG-D1S', 'Balanced diaphragm first stage DIN', 'Regulators & Air', 'Environmentally sealed first stage for cold water.', '429.00', 0.9, None,
     {'connection': 'DIN', 'stage': 'first stage'}),
    ('REG-Y1S', 'Balanced diaphragm first stage yoke', 'Regulators & Air', 'Yoke (INT) first stage for resort tanks.', '409.00', 1.0, 'summer',
     {'connection': 'yoke', 'stage': 'first stage'}),
    ('REG-D1P', 'Piston first stage DIN', 'Regulators & Air', 'Simple, robust balanced piston first stage.', '329.00', 0.7, None,
     {'connection': 'DIN', 'stage': 'first stage'}),
    ('REG-Y1P', 'Piston first stage yoke', 'Regulators & Air', 'Balanced piston first stage with yoke clamp.', '309.00', 0.8, 'summer',
     {'connection': 'yoke', 'stage': 'first stage'}),
    ('REG-D1C', 'Cold-water first stage DIN', 'Regulators & Air', 'Freeze-resistant first stage for ice diving.', '549.00', 0.4, 'cold',
     {'connection': 'DIN', 'stage': 'first stage'}),
    ('REG-Y1T', 'Travel first stage yoke', 'Regulators & Air', 'Compact lightweight first stage for travel.', '359.00', 0.6, 'summer',
     {'connection': 'yoke', 'stage': 'first stage'}),
    ('REG-2AD', 'Adjustable second stage', 'Regulators & Air', 'Breathing resistance and venturi adjustment.', '289.95', 1.0, None,
     {'stage': 'second stage'}),
    ('REG-2CP', 'Compact second stage', 'Regulators & Air', 'Small, light second stage with a comfort bite.', '219.00', 0.8, None,
     {'stage': 'second stage'}),
    ('REG-2CW', 'Cold-water second stage', 'Regulators & Air', 'Metal heat-exchanger second stage.', '339.00', 0.4, 'cold',
     {'stage': 'second stage'}),
    ('REG-OCT', 'Alternate air second stage', 'Regulators & Air', 'High-visibility alternate air source.', '159.00', 1.1, None,
     {'stage': 'alternate air'}),
    ('REG-OCI', 'Inflator alternate air', 'Regulators & Air', 'Alternate air built into the BCD inflator.', '219.00', 0.4, None,
     {'stage': 'alternate air', 'inflator_fitting': 'standard'}),
    ('REG-SDN', 'Regulator set DIN', 'Regulators & Air', 'DIN first stage, second stage and alternate air.', '699.00', 0.8, None,
     {'connection': 'DIN', 'stage': 'first stage'}),
    ('REG-SYK', 'Regulator set yoke', 'Regulators & Air', 'Yoke first stage, second stage and alternate air.', '679.00', 1.0, 'summer',
     {'connection': 'yoke', 'stage': 'first stage'}),
    ('GAU-SPG', 'Compact pressure gauge', 'Regulators & Air', 'Easy-to-read analog submersible pressure gauge.', '109.50', 0.9, None, {}),
    ('GAU-CN2', 'Two-gauge console', 'Regulators & Air', 'Pressure and depth gauge in one console.', '219.00', 0.6, None, {}),
    ('HSE-LPS', 'Low-pressure inflator hose', 'Regulators & Air', 'Standard quick-disconnect inflator hose.', '29.95', 1.4, None,
     {'inflator_fitting': 'standard', 'hose': 'low-pressure inflator'}),
    ('HSE-LPP', 'Proprietary inflator hose', 'Regulators & Air', 'Inflator hose for the fold-flat travel BCD.', '39.95', 0.3, None,
     {'inflator_fitting': 'proprietary', 'hose': 'low-pressure inflator'}),
    ('HSE-BRD', 'Braided regulator hose', 'Regulators & Air', 'Flexible braided second-stage hose, 76 cm.', '64.95', 1.0, None, {'hose': 'second stage'}),
    ('HSE-HPS', 'High-pressure gauge hose', 'Regulators & Air', 'Replacement high-pressure hose, 61 cm.', '44.95', 0.6, None, {'hose': 'high pressure'}),
    # Dive Computers & Instruments
    ('CMP-WR1', 'Wrist dive computer', 'Dive Computers & Instruments', 'Nitrox-capable wrist computer with a clear display.', '389.00', 1.8, 'summer',
     {'modes': 'air and nitrox', 'depth_rating': '100 m'}),
    ('CMP-WR2', 'Colour-screen wrist dive computer', 'Dive Computers & Instruments', 'Bright colour screen and digital compass.', '649.00', 1.0, None,
     {'modes': 'air, nitrox and gauge', 'depth_rating': '120 m'}),
    ('CMP-WR3', 'Entry wrist dive computer', 'Dive Computers & Instruments', 'Simple one-button computer for new divers.', '279.00', 1.7, 'summer',
     {'modes': 'air and nitrox', 'depth_rating': '80 m'}),
    ('CMP-WTC', 'Watch-style dive computer', 'Dive Computers & Instruments', 'Everyday watch that is also a full dive computer.', '799.00', 0.9, None,
     {'modes': 'air, nitrox, freedive', 'depth_rating': '100 m'}),
    ('CMP-TEC', 'Trimix dive computer', 'Dive Computers & Instruments', 'Multi-gas trimix computer for technical diving.', '1199.00', 0.3, None,
     {'modes': 'trimix, nitrox, CCR', 'depth_rating': '200 m'}),
    ('CMP-AI1', 'Air-integrated dive computer', 'Dive Computers & Instruments', 'Wireless tank pressure and gas time remaining.', '849.00', 0.7, None,
     {'modes': 'air and nitrox', 'air_integration': 'wireless'}),
    ('CMP-AI2', 'Hoseless air-integrated dive computer', 'Dive Computers & Instruments', 'Two-transmitter air integration.', '1049.00', 0.3, None,
     {'modes': 'air, nitrox, trimix', 'air_integration': 'wireless'}),
    ('CMP-CON', 'Console dive computer', 'Dive Computers & Instruments', 'Rugged console computer with pressure gauge.', '579.00', 0.5, None,
     {'modes': 'air and nitrox'}),
    ('CMP-TRX', 'Tank pressure transmitter', 'Dive Computers & Instruments', 'Wireless transmitter for air-integrated computers.', '349.00', 0.4, None, {}),
    ('INS-CMP', 'Wrist compass', 'Dive Computers & Instruments', 'Luminous underwater compass with rotating bezel.', '119.95', 0.8, None, {}),
    ('INS-CMS', 'Slate-mounted compass', 'Dive Computers & Instruments', 'Compass on a writing slate for navigation.', '89.95', 0.4, None, {}),
    ('INS-DPG', 'Depth and timing gauge', 'Dive Computers & Instruments', 'Analog depth gauge with elapsed-time bezel.', '149.00', 0.4, None, {}),
    ('INS-THM', 'Clip-on dive thermometer', 'Dive Computers & Instruments', 'Clip-on thermometer for water temperature.', '24.95', 0.7, None, {}),
    # Dive Lights
    ('LGT-PR1', 'Rechargeable primary dive light', 'Dive Lights', '2,000 lumen rechargeable primary light.', '249.00', 1.1, 'cold', {'lumens': 2000}),
    ('LGT-PR2', 'Canister primary dive light', 'Dive Lights', 'Canister light with a 4-hour burn time.', '699.00', 0.3, 'cold', {'lumens': 3500}),
    ('LGT-PR3', 'Compact primary torch', 'Dive Lights', 'Pocket-size 1,200 lumen torch.', '159.00', 1.3, None, {'lumens': 1200}),
    ('LGT-BK1', 'Backup dive light', 'Dive Lights', 'Small backup light with a bungee mount.', '89.95', 1.2, None, {'lumens': 600}),
    ('LGT-BK2', 'Mini backup torch', 'Dive Lights', 'AA-powered mini torch for your BCD pocket.', '49.95', 1.4, None, {'lumens': 300}),
    ('LGT-BK3', 'Marker strobe light', 'Dive Lights', 'Flashing marker strobe for night dives.', '39.95', 1.0, None, {}),
    ('LGT-VID', 'Video dive light', 'Dive Lights', 'Wide-beam 4,000 lumen video light.', '429.00', 0.4, None, {'lumens': 4000}),
    ('LGT-VD2', 'Compact video dive light', 'Dive Lights', 'Small wide-beam light for action cameras.', '189.00', 0.6, 'summer', {'lumens': 2000}),
    ('LGT-HND', 'Snorkel hand torch', 'Dive Lights', 'Floating hand torch for night snorkelling.', '34.95', 0.9, 'summer', {'lumens': 250}),
    # Accessories & Safety
    ('ACC-SMB', 'Surface marker buoy', 'Accessories & Safety', 'Bright delayed surface marker buoy.', '79.95', 1.4, None, {}),
    ('ACC-SMC', 'Closed surface marker buoy', 'Accessories & Safety', 'Closed SMB with an over-pressure valve.', '99.95', 0.8, None, {}),
    ('ACC-RL1', 'Dive reel with line', 'Accessories & Safety', 'Ratchet reel with 45 m of line.', '69.95', 0.8, None, {}),
    ('ACC-RL2', 'Cave reel', 'Accessories & Safety', 'Large-capacity reel for line laying.', '139.00', 0.2, None, {}),
    ('ACC-SP1', 'Finger spool with line', 'Accessories & Safety', 'Compact 30 m finger spool.', '39.00', 1.2, None, {}),
    ('ACC-SP2', 'Large finger spool', 'Accessories & Safety', '45 m finger spool with a double ender.', '49.00', 0.6, None, {}),
    ('ACC-KNF', 'Stainless dive knife', 'Accessories & Safety', 'Corrosion-resistant knife with a sheath.', '69.95', 1.0, None, {}),
    ('ACC-KN2', 'Titanium dive knife', 'Accessories & Safety', 'Light, rust-free titanium blade.', '119.00', 0.4, None, {}),
    ('ACC-CUT', 'Dive line cutter', 'Accessories & Safety', 'Compact line cutter with a replaceable blade.', '29.95', 1.3, None, {}),
    ('ACC-WHS', 'Waterproof signal whistle', 'Accessories & Safety', 'High-volume whistle for surface signalling.', '12.50', 1.6, None, {}),
    ('ACC-MSH', 'Mesh gear bag', 'Accessories & Safety', 'Drain-fast mesh bag for fins and mask.', '49.95', 1.3, 'summer', {}),
    ('ACC-RLR', 'Roller gear bag', 'Accessories & Safety', 'Wheeled bag sized for a full set of gear.', '219.00', 0.6, 'summer', {}),
    ('ACC-DRY', 'Dry bag 20 L', 'Accessories & Safety', 'Roll-top dry bag for the boat.', '39.95', 1.4, 'summer', {}),
    ('ACC-DR2', 'Dry bag 5 L', 'Accessories & Safety', 'Small roll-top dry bag for keys and phone.', '19.95', 1.5, 'summer', {}),
    ('ACC-DEF', 'Mask defog gel', 'Accessories & Safety', 'Biodegradable defog gel, 30 ml.', '9.95', 3.0, 'summer', {}),
    ('ACC-STR', 'Neoprene mask strap', 'Accessories & Safety', 'Comfort strap that does not pull hair.', '14.95', 1.6, None, {}),
    ('ACC-WBL', 'Weight belt with buckle', 'Accessories & Safety', 'Webbing weight belt with a stainless buckle.', '29.95', 0.9, None, {}),
    ('ACC-TBG', 'Tank banger', 'Accessories & Safety', 'Elastic tank banger for buddy signalling.', '14.95', 1.0, None, {}),
    ('ACC-SAD', 'Save-a-dive kit', 'Accessories & Safety', 'O-rings, mouthpiece, straps and tools.', '44.95', 1.1, None, {}),
    ('ACC-LOG', 'Waterproof dive logbook', 'Accessories & Safety', 'Logbook with 100 waterproof pages.', '24.95', 0.8, None, {}),
    ('ACC-SLT', 'Wrist writing slate', 'Accessories & Safety', 'Wrist slate with pencil.', '19.95', 0.7, None, {}),
)

# (sku prefix, family slug, name, category, description, price, chart, popularity, season, attributes)
FAMILIES = (
    ('WS3-SHT', 'lagoon-3mm-shorty', 'Lagoon 3 mm shorty wetsuit', 'Wetsuits & Exposure',
     'Short-arm, short-leg 3 mm suit for tropical water.', '149.00', WETSUIT_CHART, 1.6, 'summer',
     {'thickness_mm': 3, 'material': 'stretch neoprene', 'zip': 'back zip', 'style': 'shorty'}),
    ('WS3-FUL', 'reef-3mm-wetsuit', 'Reef 3 mm wetsuit', 'Wetsuits & Exposure',
     'Full-length 3 mm suit for warm water.', '279.95', WETSUIT_CHART, 1.4, 'summer',
     {'thickness_mm': 3, 'material': 'stretch neoprene', 'zip': 'back zip'}),
    ('WS5-CST', 'coastal-5mm-wetsuit', 'Coastal 5 mm wetsuit', 'Wetsuits & Exposure',
     'Stretch 5 mm full suit for cool coastal water.', '389.00', WETSUIT_CHART, 1.2, None,
     {'thickness_mm': 5, 'material': 'stretch neoprene', 'zip': 'chest zip'}),
    ('WS7-PAC', 'pacific-7mm-wetsuit', 'Pacific 7 mm wetsuit', 'Wetsuits & Exposure',
     'Cold-water 7 mm full suit with sealed seams and a back zip.', '459.00', WETSUIT_CHART, 0.9, 'cold',
     {'thickness_mm': 7, 'material': 'neoprene', 'zip': 'back zip'}),
    ('HD5-NEO', 'kelp-5mm-hood', 'Kelp 5 mm dive hood', 'Wetsuits & Exposure',
     'Thermal hood with a comfortable face seal.', '69.95', HOOD_CHART, 0.8, 'cold', {'thickness_mm': 5}),
    ('GL3-NEO', 'grip-3mm-gloves', 'Grip 3 mm dive gloves', 'Wetsuits & Exposure',
     'Textured palms for warmth and grip.', '59.95', GLOVE_CHART, 0.9, 'cold', {'thickness_mm': 3}),
    ('FN-PDL', 'current-paddle-fins', 'Current open-heel paddle fins', 'Fins & Boots',
     'Responsive paddle blade with spring straps.', '189.00', FIN_CHART, 1.5, 'summer',
     {'fitting': 'open heel', 'blade': 'paddle'}),
    ('FN-SPL', 'glide-split-fins', 'Glide split-blade fins', 'Fins & Boots',
     'Efficient split blade with adjustable straps.', '219.95', FIN_CHART, 1.0, 'summer',
     {'fitting': 'open heel', 'blade': 'split'}),
    ('FN-JET', 'harbour-jet-fins', 'Harbour rubber jet fins', 'Fins & Boots',
     'Heavy-duty vented rubber fins for frog kicking.', '199.00', FIN_CHART, 0.6, None,
     {'fitting': 'open heel', 'blade': 'vented rubber'}),
    ('FN-FFT', 'shoal-full-foot-fins', 'Shoal full-foot fins', 'Fins & Boots',
     'Comfortable full-foot fins for snorkelling.', '99.00', FIN_CHART, 1.8, 'summer',
     {'fitting': 'full foot', 'blade': 'paddle'}),
    ('BT5-ROC', 'rockpool-5mm-boots', 'Rockpool 5 mm dive boots', 'Fins & Boots',
     'Reinforced-sole boots for shore entries.', '89.95', BOOT_CHART, 1.1, None,
     {'thickness_mm': 5, 'sole': 'hard'}),
    ('BT3-SFT', 'sandbar-3mm-boots', 'Sandbar 3 mm dive boots', 'Fins & Boots',
     'Light soft-sole boots for warm water.', '64.95', BOOT_CHART, 0.9, 'summer',
     {'thickness_mm': 3, 'sole': 'soft'}),
    ('BCD-REEF', 'reef-jacket-bcd', 'Reef jacket BCD', 'BCDs',
     'Jacket-style BCD with integrated weight pockets and a single cam band.', '649.00', BCD_CHART, 0.8, None,
     {'inflator_fitting': 'standard', 'tank_mount': 'single', 'weight_pockets': 'integrated'}),
    ('BCD-DRF', 'drift-jacket-bcd', 'Drift jacket BCD', 'BCDs',
     'Entry jacket BCD with generous pockets.', '479.00', BCD_CHART, 0.9, 'summer',
     {'inflator_fitting': 'standard', 'tank_mount': 'single', 'weight_pockets': 'integrated'}),
    ('BCD-BKI', 'trim-back-inflate-bcd', 'Trim back-inflate BCD', 'BCDs',
     'Back-inflate bladder for horizontal trim.', '699.00', BCD_CHART, 0.5, None,
     {'inflator_fitting': 'standard', 'tank_mount': 'single', 'weight_pockets': 'integrated'}),
)


def products():
    """Every ProductDef, unsized first, then each family size by size."""
    defs = [ProductDef(sku, name, cat, desc, price, pop, season, dict(attrs))
            for sku, name, cat, desc, price, pop, season, attrs in SINGLE]
    for prefix, slug, name, cat, desc, price, chart, pop, season, attrs in FAMILIES:
        for row in chart:
            size = row['size']
            defs.append(ProductDef(
                f'{prefix}-{size}', f'{name} — {size}', cat, desc, price,
                pop * SIZE_DEMAND.get(size, 1.0) / 2.0, season,
                {'family': slug, 'size': size, **attrs}, [dict(r) for r in chart],
            ))
    return defs
