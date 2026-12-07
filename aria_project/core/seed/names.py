"""Committed word lists for synthetic people and streets (seed_business).

ALL SYNTHETIC: first and last names are combined at random, so no generated person is a real
individual; emails use the reserved example.test domain and phone numbers the fictional
555-01xx range. Never add real customer data here.
"""

FIRST_NAMES = (
    'Avery', 'Jordan', 'Taylor', 'Riley', 'Casey', 'Morgan', 'Quinn', 'Rowan', 'Skyler', 'Emerson',
    'Amara', 'Kwame', 'Zainab', 'Tariq', 'Leila', 'Omar', 'Yara', 'Nadia', 'Farid', 'Samira',
    'Mei', 'Hiroshi', 'Yuki', 'Jun', 'Min-jun', 'Seo-yeon', 'Wei', 'Lian', 'Kenji', 'Aiko',
    'Priya', 'Arjun', 'Ananya', 'Rohan', 'Kavya', 'Vikram', 'Meera', 'Ishaan', 'Divya', 'Sanjay',
    'Sofia', 'Mateo', 'Valentina', 'Diego', 'Camila', 'Lucas', 'Isabela', 'Javier', 'Lucia', 'Andres',
    'Chloe', 'Liam', 'Emma', 'Noah', 'Olivia', 'Ethan', 'Ava', 'Mason', 'Mia', 'Logan',
    'Aiyana', 'Takoda', 'Nayeli', 'Koa', 'Leilani', 'Kai', 'Malia', 'Nalu', 'Ayasha', 'Elan',
    'Ingrid', 'Lars', 'Freya', 'Soren', 'Astrid', 'Nils', 'Elin', 'Henrik', 'Saoirse', 'Cian',
    'Chidi', 'Ngozi', 'Femi', 'Ama', 'Kofi', 'Abena', 'Thandiwe', 'Sipho', 'Wanjiru', 'Baraka',
    'Anh', 'Minh', 'Linh', 'Tuan', 'Mai', 'Rafael', 'Beatriz', 'Tiago', 'Ines', 'Joao',
    'Elena', 'Nikolai', 'Katya', 'Dmitri', 'Zofia', 'Piotr', 'Agnieszka', 'Marek', 'Hana', 'Tomas',
    'Grace', 'Owen', 'Hazel', 'Felix', 'Iris', 'Theo', 'Nora', 'Miles', 'Ruby', 'Jasper',
)

LAST_NAMES = (
    'Morgan', 'Lee', 'Kim', 'Patel', 'Nguyen', 'Bennett', 'Rivera', 'Wilson', 'Chen', 'Reed',
    'Okafor', 'Mensah', 'Adeyemi', 'Owusu', 'Nkosi', 'Kariuki', 'Diallo', 'Haddad', 'Khalil', 'Nasser',
    'Tanaka', 'Sato', 'Watanabe', 'Park', 'Choi', 'Wang', 'Liu', 'Zhang', 'Huang', 'Lin',
    'Sharma', 'Gupta', 'Iyer', 'Reddy', 'Singh', 'Kapoor', 'Mehta', 'Nair', 'Das', 'Bose',
    'Garcia', 'Martinez', 'Lopez', 'Hernandez', 'Gonzalez', 'Ramirez', 'Torres', 'Flores', 'Vargas', 'Castillo',
    'Tremblay', 'Gagnon', 'Roy', 'Cote', 'Bouchard', 'Gauthier', 'Morin', 'Lavoie', 'Fortin', 'Pelletier',
    'Smith', 'Brown', 'Taylor', 'Campbell', 'Anderson', 'Thompson', 'MacDonald', 'Stewart', 'Murray', 'Fraser',
    'Johansson', 'Lindqvist', 'Nielsen', 'Larsen', 'Berg', 'Haugen', 'Virtanen', 'Murphy', 'Kelly', 'Byrne',
    'Kowalski', 'Nowak', 'Novak', 'Horvat', 'Petrov', 'Ivanova', 'Popescu', 'Silva', 'Santos', 'Oliveira',
    'Tran', 'Pham', 'Hoang', 'Kahale', 'Akana', 'Begay', 'Yazzie', 'Whitehorse', 'Running Water', 'Bear',
    'Rossi', 'Bianchi', 'Romano', 'Moreau', 'Dubois', 'Laurent', 'Schmidt', 'Weber', 'Fischer', 'Becker',
    'Cohen', 'Levi', 'Friedman', 'Ahmadi', 'Hosseini', 'Rahimi', 'Yilmaz', 'Demir', 'Aydin', 'Sahin',
)

# street name parts: "{number} {name} {suffix}", e.g. "1204 Kelp Harbour Road"
STREET_NAMES = (
    'Kelp', 'Harbour', 'Coral', 'Tideline', 'Lighthouse', 'Seagrass', 'Driftwood', 'Anchor', 'Gull',
    'Shoreline', 'Saltmarsh', 'Pebble', 'Lagoon', 'Breakwater', 'Cove', 'Pier', 'Mariner', 'Osprey',
    'Heron', 'Cedar', 'Maple', 'Birch', 'Spruce', 'Willow', 'Aspen', 'Juniper', 'Larch', 'Alder',
    'Bayview', 'Seaview', 'Riverside', 'Lakeshore', 'Hillcrest', 'Meadow', 'Orchard', 'Granite',
)
STREET_SUFFIXES = ('Street', 'Avenue', 'Road', 'Drive', 'Lane', 'Crescent', 'Way', 'Court', 'Place',
                   'Boulevard', 'Terrace', 'Trail')
