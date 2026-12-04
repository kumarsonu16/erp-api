"""GST reference data and the offline derivation rules for customers."""

from typing import Literal, Protocol

from pydantic import BaseModel

from app.config import get_settings

STATES: dict[str, str] = {
    "01": "Jammu & Kashmir",
    "02": "Himachal Pradesh",
    "03": "Punjab",
    "04": "Chandigarh",
    "05": "Uttarakhand",
    "06": "Haryana",
    "07": "Delhi",
    "08": "Rajasthan",
    "09": "Uttar Pradesh",
    "10": "Bihar",
    "11": "Sikkim",
    "12": "Arunachal Pradesh",
    "13": "Nagaland",
    "14": "Manipur",
    "15": "Mizoram",
    "16": "Tripura",
    "17": "Meghalaya",
    "18": "Assam",
    "19": "West Bengal",
    "20": "Jharkhand",
    "21": "Odisha",
    "22": "Chhattisgarh",
    "23": "Madhya Pradesh",
    "24": "Gujarat",
    "26": "Dadra & Nagar Haveli and Daman & Diu",
    "27": "Maharashtra",
    "29": "Karnataka",
    "30": "Goa",
    "31": "Lakshadweep",
    "32": "Kerala",
    "33": "Tamil Nadu",
    "34": "Puducherry",
    "35": "Andaman & Nicobar Islands",
    "36": "Telangana",
    "37": "Andhra Pradesh",
    "38": "Ladakh",
    "97": "Other Territory",
}

CustomerType = Literal["individual", "company"]
RegistrationType = Literal[
    "regular", "composition", "sez", "unregistered", "consumer", "overseas", "uin"
]
REGISTRATION_TYPES: tuple[str, ...] = (
    "regular",
    "composition",
    "sez",
    "unregistered",
    "consumer",
    "overseas",
    "uin",
)
OTHER_TERRITORY = "97"


def suggest_registration_type(customer_type: str, gstin: str | None) -> str:
    """GSTIN → regular (an Individual can be registered); else consumer /
    unregistered by customer type."""
    if gstin:
        return "regular"
    return "consumer" if customer_type == "individual" else "unregistered"


def derive_place_of_supply(
    gstin: str | None, billing_state: str | None, registration_type: str | None
) -> str | None:
    """GSTIN state code → billing address state → 97 for overseas → None."""
    if gstin and gstin[:2] in STATES:
        return gstin[:2]
    if billing_state:
        return billing_state
    if registration_type == "overseas":
        return OTHER_TERRITORY
    return None


class ExistingCustomer(BaseModel):
    id: str
    client_id: str
    name: str


class GstinLookupResult(BaseModel):
    gstin: str
    valid: bool
    pan: str | None
    state_code: str | None
    state_name: str | None
    place_of_supply: str | None
    suggested_registration_type: str | None
    legal_name: str | None
    trade_name: str | None
    gst_status: str | None
    fetched: bool
    message: str | None
    existing_customer: ExistingCustomer | None = None


class GstinLookupProvider(Protocol):
    def lookup(self, gstin: str) -> GstinLookupResult:
        """`gstin` is already normalised and valid."""
        ...


LOCAL_MESSAGE = "Online GST lookup is not configured — enter these details manually"


class LocalGstinLookup:
    """Offline: derives what the GSTIN itself encodes; names and status are
    left for manual entry."""

    def lookup(self, gstin: str) -> GstinLookupResult:
        code = gstin[:2]
        return GstinLookupResult(
            gstin=gstin,
            valid=True,
            pan=gstin[2:12],
            state_code=code,
            state_name=STATES.get(code),
            place_of_supply=derive_place_of_supply(gstin, None, None),
            suggested_registration_type=suggest_registration_type("company", gstin),
            legal_name=None,
            trade_name=None,
            gst_status=None,
            fetched=False,
            message=LOCAL_MESSAGE,
        )


def get_gstin_lookup() -> GstinLookupProvider:
    get_settings()  # only "local" ships; extend on provider name here
    return LocalGstinLookup()
