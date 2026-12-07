"""Synthetic addresses for seed_business: realistic province/state spread, fake streets.

Weights are rough population shares (only the relative size matters). City names and postal
code prefixes are public geography; street numbers and names are random (core/seed/names.py).
"""
from .names import STREET_NAMES, STREET_SUFFIXES

# share of customers (and guest orders) per country
COUNTRY_WEIGHTS = (('CA', 60), ('US', 40))

# region: (weight, (cities...), postal prefixes: CA first letters / US 3-digit ZIP prefixes, area codes)
CA_REGIONS = {
    'ON': (38.5, ('Toronto', 'Ottawa', 'Hamilton', 'London', 'Kingston', 'Barrie', 'Sudbury', 'Waterloo'),
           ('K', 'L', 'M', 'N', 'P'), ('416', '613', '905', '519', '705')),
    'QC': (22.0, ('Montreal', 'Quebec City', 'Laval', 'Gatineau', 'Sherbrooke', 'Trois-Rivieres'),
           ('G', 'H', 'J'), ('514', '418', '450', '819')),
    'BC': (13.8, ('Vancouver', 'Victoria', 'Nanaimo', 'Kelowna', 'Surrey', 'Tofino', 'Squamish'),
           ('V',), ('604', '250', '778')),
    'AB': (11.9, ('Calgary', 'Edmonton', 'Red Deer', 'Lethbridge', 'Canmore'), ('T',), ('403', '780')),
    'MB': (3.6, ('Winnipeg', 'Brandon', 'Steinbach'), ('R',), ('204',)),
    'SK': (3.0, ('Saskatoon', 'Regina', 'Prince Albert'), ('S',), ('306',)),
    'NS': (2.7, ('Halifax', 'Dartmouth', 'Lunenburg', 'Sydney'), ('B',), ('902',)),
    'NB': (2.1, ('Moncton', 'Saint John', 'Fredericton'), ('E',), ('506',)),
    'NL': (1.4, ("St. John's", 'Corner Brook', 'Gander'), ('A',), ('709',)),
    'PE': (0.4, ('Charlottetown', 'Summerside'), ('C',), ('902',)),
    'NT': (0.12, ('Yellowknife',), ('X',), ('867',)),
    'YT': (0.11, ('Whitehorse',), ('Y',), ('867',)),
    'NU': (0.1, ('Iqaluit',), ('X',), ('867',)),
}

US_REGIONS = {
    'CA': (11.7, ('San Diego', 'Los Angeles', 'Monterey', 'San Francisco', 'Santa Cruz', 'Long Beach'),
           ('900', '921', '939', '941', '950'), ('619', '213', '831', '415')),
    'TX': (9.0, ('Houston', 'Austin', 'Dallas', 'Corpus Christi', 'San Antonio'), ('770', '787', '752', '784'),
           ('713', '512', '214', '361')),
    'FL': (6.7, ('Miami', 'Key West', 'Tampa', 'Orlando', 'Jacksonville', 'Fort Lauderdale'),
           ('331', '330', '336', '328', '322'), ('305', '813', '407', '904')),
    'NY': (5.9, ('New York', 'Buffalo', 'Rochester', 'Albany', 'Montauk'), ('100', '142', '146', '122'),
           ('212', '716', '585', '518')),
    'PA': (3.9, ('Philadelphia', 'Pittsburgh', 'Allentown'), ('191', '152', '181'), ('215', '412', '610')),
    'IL': (3.8, ('Chicago', 'Springfield', 'Naperville'), ('606', '627', '605'), ('312', '217', '630')),
    'OH': (3.5, ('Columbus', 'Cleveland', 'Cincinnati'), ('432', '441', '452'), ('614', '216', '513')),
    'GA': (3.3, ('Atlanta', 'Savannah', 'Athens'), ('303', '314', '306'), ('404', '912', '706')),
    'NC': (3.2, ('Charlotte', 'Raleigh', 'Wilmington'), ('282', '276', '284'), ('704', '919', '910')),
    'MI': (3.0, ('Detroit', 'Grand Rapids', 'Traverse City'), ('482', '495', '496'), ('313', '616', '231')),
    'NJ': (2.8, ('Newark', 'Jersey City', 'Atlantic City'), ('071', '073', '084'), ('973', '201', '609')),
    'VA': (2.6, ('Virginia Beach', 'Richmond', 'Norfolk'), ('234', '232', '235'), ('757', '804')),
    'WA': (2.3, ('Seattle', 'Tacoma', 'Spokane', 'Bellingham'), ('981', '984', '992', '982'),
           ('206', '253', '509', '360')),
    'AZ': (2.2, ('Phoenix', 'Tucson', 'Flagstaff'), ('850', '857', '860'), ('602', '520', '928')),
    'MA': (2.1, ('Boston', 'Gloucester', 'Worcester'), ('021', '019', '016'), ('617', '978', '508')),
    'TN': (2.1, ('Nashville', 'Memphis', 'Knoxville'), ('372', '381', '379'), ('615', '901', '865')),
    'IN': (2.0, ('Indianapolis', 'Fort Wayne'), ('462', '468'), ('317', '260')),
    'MD': (1.8, ('Baltimore', 'Annapolis', 'Ocean City'), ('212', '214', '218'), ('410', '443')),
    'MO': (1.8, ('St. Louis', 'Kansas City'), ('631', '641'), ('314', '816')),
    'WI': (1.8, ('Milwaukee', 'Madison'), ('532', '537'), ('414', '608')),
    'CO': (1.7, ('Denver', 'Boulder', 'Colorado Springs'), ('802', '803', '809'), ('303', '720', '719')),
    'MN': (1.7, ('Minneapolis', 'Saint Paul', 'Duluth'), ('554', '551', '558'), ('612', '651', '218')),
    'SC': (1.6, ('Charleston', 'Columbia', 'Myrtle Beach'), ('294', '292', '295'), ('843', '803')),
    'AL': (1.5, ('Birmingham', 'Mobile', 'Huntsville'), ('352', '366', '358'), ('205', '251', '256')),
    'LA': (1.4, ('New Orleans', 'Baton Rouge'), ('701', '708'), ('504', '225')),
    'KY': (1.4, ('Louisville', 'Lexington'), ('402', '405'), ('502', '859')),
    'OR': (1.3, ('Portland', 'Eugene', 'Newport'), ('972', '974', '973'), ('503', '541')),
    'OK': (1.2, ('Oklahoma City', 'Tulsa'), ('731', '741'), ('405', '918')),
    'CT': (1.1, ('Hartford', 'New Haven', 'Mystic'), ('061', '065', '063'), ('860', '203')),
    'UT': (1.0, ('Salt Lake City', 'Provo'), ('841', '846'), ('801', '385')),
    'IA': (0.95, ('Des Moines', 'Cedar Rapids'), ('503', '524'), ('515', '319')),
    'NV': (0.95, ('Las Vegas', 'Reno'), ('891', '895'), ('702', '775')),
    'AR': (0.9, ('Little Rock', 'Fayetteville'), ('722', '727'), ('501', '479')),
    'MS': (0.9, ('Jackson', 'Gulfport'), ('392', '395'), ('601', '228')),
    'KS': (0.9, ('Wichita', 'Topeka'), ('672', '666'), ('316', '785')),
    'NM': (0.65, ('Albuquerque', 'Santa Fe'), ('871', '875'), ('505',)),
    'NE': (0.6, ('Omaha', 'Lincoln'), ('681', '685'), ('402',)),
    'ID': (0.6, ('Boise', 'Coeur d\'Alene'), ('837', '838'), ('208',)),
    'WV': (0.5, ('Charleston', 'Morgantown'), ('253', '265'), ('304',)),
    'HI': (0.45, ('Honolulu', 'Kailua-Kona', 'Lahaina', 'Hilo'), ('968', '967'), ('808',)),
    'NH': (0.42, ('Manchester', 'Portsmouth'), ('031', '038'), ('603',)),
    'ME': (0.42, ('Portland', 'Bar Harbor'), ('041', '046'), ('207',)),
    'MT': (0.33, ('Billings', 'Missoula'), ('591', '598'), ('406',)),
    'RI': (0.33, ('Providence', 'Newport'), ('029', '028'), ('401',)),
    'DE': (0.3, ('Wilmington', 'Lewes'), ('198', '199'), ('302',)),
    'SD': (0.27, ('Sioux Falls', 'Rapid City'), ('571', '577'), ('605',)),
    'ND': (0.23, ('Fargo', 'Bismarck'), ('581', '585'), ('701',)),
    'AK': (0.22, ('Anchorage', 'Juneau'), ('995', '998'), ('907',)),
    'DC': (0.2, ('Washington',), ('200',), ('202',)),
    'VT': (0.19, ('Burlington', 'Montpelier'), ('054', '056'), ('802',)),
    'WY': (0.17, ('Cheyenne', 'Casper'), ('820', '826'), ('307',)),
}

REGIONS = {'CA': CA_REGIONS, 'US': US_REGIONS}
_CA_LETTERS = 'ABCEGHJKLMNPRSTVWXYZ'  # letters used in Canadian postal codes


def region_table(country):
    """(codes, cumulative weights) for rng.choices."""
    table = REGIONS[country]
    codes = sorted(table)
    total, cum = 0.0, []
    for code in codes:
        total += table[code][0]
        cum.append(total)
    return codes, cum


def postal_code(rng, country, region):
    prefixes = REGIONS[country][region][2]
    if country == 'CA':
        first = rng.choice(prefixes)
        return (f'{first}{rng.randint(0, 9)}{rng.choice(_CA_LETTERS)} '
                f'{rng.randint(0, 9)}{rng.choice(_CA_LETTERS)}{rng.randint(0, 9)}')
    return f'{rng.choice(prefixes)}{rng.randint(0, 99):02d}'


def phone(rng, country, region):
    # 555-0100..0199 is reserved for fictional use
    return f'{rng.choice(REGIONS[country][region][3])}-555-01{rng.randint(0, 99):02d}'


def address(rng, country, region):
    """dict with line1, line2, city, region, postal_code, country."""
    line2 = None
    if rng.random() < 0.18:
        line2 = f'Unit {rng.randint(1, 40)}{rng.choice("ABCD") if rng.random() < 0.3 else ""}'
    return {
        'line1': f'{rng.randint(1, 9899)} {rng.choice(STREET_NAMES)} {rng.choice(STREET_SUFFIXES)}',
        'line2': line2,
        'city': rng.choice(REGIONS[country][region][1]),
        'region': region,
        'postal_code': postal_code(rng, country, region),
        'country': country,
    }
