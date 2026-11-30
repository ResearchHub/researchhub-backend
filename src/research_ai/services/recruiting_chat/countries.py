"""Countries and region shortcuts for the recruiting location filter.

``COUNTRIES`` maps each ISO 3166-1 alpha-2 code (plus ``XK``, which OpenAlex
uses for Kosovo) to a short English name for the chat's filter lines, and
``CONTINENTS`` to its continent. ``expand_region`` turns a shortcut such as
"EU" or "Europe" into codes; the server stores only codes. ``RAIL_SHORTCUTS``
are the chips the filter rail offers. ``NAMED_REGIONS`` are the regions the
rail shows by name when a filter holds exactly their countries, each expanding
to exactly what ``expand_region`` gives the agent for the same region.

This is the one definition: the web reads all of it from
``recruiting/filter-options/`` (``filter_options``).
"""

# code, continent (AF, AN, AS, EU, NA, OC, SA), name. Transcontinental
# countries sit where recruiters usually look for them: Russia and Cyprus in
# Europe; Turkey, Georgia, Armenia, Azerbaijan and Kazakhstan in Asia.
_TABLE = """
AD EU Andorra
AE AS United Arab Emirates
AF AS Afghanistan
AG NA Antigua and Barbuda
AI NA Anguilla
AL EU Albania
AM AS Armenia
AO AF Angola
AQ AN Antarctica
AR SA Argentina
AS OC American Samoa
AT EU Austria
AU OC Australia
AW NA Aruba
AX EU Aland Islands
AZ AS Azerbaijan
BA EU Bosnia and Herzegovina
BB NA Barbados
BD AS Bangladesh
BE EU Belgium
BF AF Burkina Faso
BG EU Bulgaria
BH AS Bahrain
BI AF Burundi
BJ AF Benin
BL NA Saint Barthelemy
BM NA Bermuda
BN AS Brunei
BO SA Bolivia
BQ NA Caribbean Netherlands
BR SA Brazil
BS NA Bahamas
BT AS Bhutan
BV AN Bouvet Island
BW AF Botswana
BY EU Belarus
BZ NA Belize
CA NA Canada
CC AS Cocos Islands
CD AF DR Congo
CF AF Central African Republic
CG AF Republic of the Congo
CH EU Switzerland
CI AF Ivory Coast
CK OC Cook Islands
CL SA Chile
CM AF Cameroon
CN AS China
CO SA Colombia
CR NA Costa Rica
CU NA Cuba
CV AF Cape Verde
CW NA Curacao
CX AS Christmas Island
CY EU Cyprus
CZ EU Czechia
DE EU Germany
DJ AF Djibouti
DK EU Denmark
DM NA Dominica
DO NA Dominican Republic
DZ AF Algeria
EC SA Ecuador
EE EU Estonia
EG AF Egypt
EH AF Western Sahara
ER AF Eritrea
ES EU Spain
ET AF Ethiopia
FI EU Finland
FJ OC Fiji
FK SA Falkland Islands
FM OC Micronesia
FO EU Faroe Islands
FR EU France
GA AF Gabon
GB EU United Kingdom
GD NA Grenada
GE AS Georgia
GF SA French Guiana
GG EU Guernsey
GH AF Ghana
GI EU Gibraltar
GL NA Greenland
GM AF Gambia
GN AF Guinea
GP NA Guadeloupe
GQ AF Equatorial Guinea
GR EU Greece
GS AN South Georgia
GT NA Guatemala
GU OC Guam
GW AF Guinea-Bissau
GY SA Guyana
HK AS Hong Kong
HM AN Heard and McDonald Islands
HN NA Honduras
HR EU Croatia
HT NA Haiti
HU EU Hungary
ID AS Indonesia
IE EU Ireland
IL AS Israel
IM EU Isle of Man
IN AS India
IO AS British Indian Ocean Territory
IQ AS Iraq
IR AS Iran
IS EU Iceland
IT EU Italy
JE EU Jersey
JM NA Jamaica
JO AS Jordan
JP AS Japan
KE AF Kenya
KG AS Kyrgyzstan
KH AS Cambodia
KI OC Kiribati
KM AF Comoros
KN NA Saint Kitts and Nevis
KP AS North Korea
KR AS South Korea
KW AS Kuwait
KY NA Cayman Islands
KZ AS Kazakhstan
LA AS Laos
LB AS Lebanon
LC NA Saint Lucia
LI EU Liechtenstein
LK AS Sri Lanka
LR AF Liberia
LS AF Lesotho
LT EU Lithuania
LU EU Luxembourg
LV EU Latvia
LY AF Libya
MA AF Morocco
MC EU Monaco
MD EU Moldova
ME EU Montenegro
MF NA Saint Martin
MG AF Madagascar
MH OC Marshall Islands
MK EU North Macedonia
ML AF Mali
MM AS Myanmar
MN AS Mongolia
MO AS Macao
MP OC Northern Mariana Islands
MQ NA Martinique
MR AF Mauritania
MS NA Montserrat
MT EU Malta
MU AF Mauritius
MV AS Maldives
MW AF Malawi
MX NA Mexico
MY AS Malaysia
MZ AF Mozambique
NA AF Namibia
NC OC New Caledonia
NE AF Niger
NF OC Norfolk Island
NG AF Nigeria
NI NA Nicaragua
NL EU Netherlands
NO EU Norway
NP AS Nepal
NR OC Nauru
NU OC Niue
NZ OC New Zealand
OM AS Oman
PA NA Panama
PE SA Peru
PF OC French Polynesia
PG OC Papua New Guinea
PH AS Philippines
PK AS Pakistan
PL EU Poland
PM NA Saint Pierre and Miquelon
PN OC Pitcairn Islands
PR NA Puerto Rico
PS AS Palestine
PT EU Portugal
PW OC Palau
PY SA Paraguay
QA AS Qatar
RE AF Reunion
RO EU Romania
RS EU Serbia
RU EU Russia
RW AF Rwanda
SA AS Saudi Arabia
SB OC Solomon Islands
SC AF Seychelles
SD AF Sudan
SE EU Sweden
SG AS Singapore
SH AF Saint Helena
SI EU Slovenia
SJ EU Svalbard and Jan Mayen
SK EU Slovakia
SL AF Sierra Leone
SM EU San Marino
SN AF Senegal
SO AF Somalia
SR SA Suriname
SS AF South Sudan
ST AF Sao Tome and Principe
SV NA El Salvador
SX NA Sint Maarten
SY AS Syria
SZ AF Eswatini
TC NA Turks and Caicos Islands
TD AF Chad
TF AN French Southern Territories
TG AF Togo
TH AS Thailand
TJ AS Tajikistan
TK OC Tokelau
TL AS Timor-Leste
TM AS Turkmenistan
TN AF Tunisia
TO OC Tonga
TR AS Turkey
TT NA Trinidad and Tobago
TV OC Tuvalu
TW AS Taiwan
TZ AF Tanzania
UA EU Ukraine
UG AF Uganda
UM OC US Minor Outlying Islands
US NA United States
UY SA Uruguay
UZ AS Uzbekistan
VA EU Vatican City
VC NA Saint Vincent and the Grenadines
VE SA Venezuela
VG NA British Virgin Islands
VI NA US Virgin Islands
VN AS Vietnam
VU OC Vanuatu
WF OC Wallis and Futuna
WS OC Samoa
XK EU Kosovo
YE AS Yemen
YT AF Mayotte
ZA AF South Africa
ZM AF Zambia
ZW AF Zimbabwe
"""


def _parse(table: str) -> tuple[dict[str, str], dict[str, str]]:
    names, continents = {}, {}
    for line in table.strip().splitlines():
        code, continent, name = line.split(" ", 2)
        names[code] = name
        continents[code] = continent
    return names, continents


COUNTRIES, CONTINENTS = _parse(_TABLE)


def _on(continent: str) -> tuple[str, ...]:
    return tuple(code for code, where in CONTINENTS.items() if where == continent)


EU = (
    "AT",
    "BE",
    "BG",
    "CY",
    "CZ",
    "DE",
    "DK",
    "EE",
    "ES",
    "FI",
    "FR",
    "GR",
    "HR",
    "HU",
    "IE",
    "IT",
    "LT",
    "LU",
    "LV",
    "MT",
    "NL",
    "PL",
    "PT",
    "RO",
    "SE",
    "SI",
    "SK",
)
MIDDLE_EAST = (
    "AE",
    "BH",
    "EG",
    "IL",
    "IQ",
    "IR",
    "JO",
    "KW",
    "LB",
    "OM",
    "PS",
    "QA",
    "SA",
    "SY",
    "TR",
    "YE",
)
_CENTRAL_ASIA = ("KZ", "KG", "TJ", "TM", "UZ", "AF")
_CAUCASUS = ("AM", "AZ", "GE")
# "Europe" as a place to recruit leaves out Russia and Belarus, which the
# continent table puts in Europe. Empty this to put them back.
_OUTSIDE_EUROPE_REGION = ("RU", "BY")

# Lower-cased shortcut -> country codes.
REGIONS: dict[str, tuple[str, ...]] = {
    "eu": EU,
    "european union": EU,
    "eea": (*EU, "IS", "LI", "NO"),
    "europe": tuple(c for c in _on("EU") if c not in _OUTSIDE_EUROPE_REGION),
    "nordics": ("DK", "FI", "IS", "NO", "SE"),
    "scandinavia": ("DK", "NO", "SE"),
    "dach": ("AT", "CH", "DE"),
    "benelux": ("BE", "LU", "NL"),
    "uk": ("GB",),
    "north america": ("CA", "MX", "US"),
    "latin america": (
        "AR",
        "BO",
        "BR",
        "CL",
        "CO",
        "CR",
        "CU",
        "DO",
        "EC",
        "GT",
        "HN",
        "MX",
        "NI",
        "PA",
        "PE",
        "PR",
        "PY",
        "SV",
        "UY",
        "VE",
    ),
    "south america": _on("SA"),
    "middle east": MIDDLE_EAST,
    "asia": _on("AS"),
    "apac": tuple(
        code
        for code in (*_on("AS"), *_on("OC"))
        if code not in MIDDLE_EAST + _CENTRAL_ASIA + _CAUCASUS
    ),
    "africa": _on("AF"),
    "oceania": _on("OC"),
}


# The filter rail's chips, in order: (id, label, country codes). Places where
# a job's work permission is one question, so no continents.
RAIL_SHORTCUTS = (
    ("us", "US", ("US",)),
    ("uk", "UK", ("GB",)),
    ("ca", "Canada", ("CA",)),
    ("eu", "EU", EU),
)

# Regions the rail names instead of listing their countries, such as one the
# agent read from the brief: (id, label, ``REGIONS`` key).
NAMED_REGIONS = (
    ("eu", "EU", "eu"),
    ("europe", "Europe", "europe"),
    ("north-america", "North America", "north america"),
    ("asia-pacific", "Asia-Pacific", "apac"),
)


def expand_region(value: str) -> tuple[str, ...] | None:
    """The country codes a region shortcut stands for; ``None`` if not one."""
    return REGIONS.get(" ".join(str(value).lower().split()))


def country_name(code: str) -> str:
    return COUNTRIES.get(code, code)
