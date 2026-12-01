# Grants from donor-advised funds outside Endaoment are recommended to Endaoment,
# the public charity that holds the ResearchHub Charitable Fund, with a purpose
# line naming the fund and the pledge's reference code.
DAF_GRANT_RECIPIENT_NAME = "Endaoment"
DAF_GRANT_RECIPIENT_EIN = "84-4661797"
DAF_GRANT_FUND_NAME = "ResearchHub Charitable Fund"

DAF_GRANT_REFERENCE_PREFIX = "RH-"
DAF_GRANT_REFERENCE_LENGTH = 5
# No 0/O, 1/I/L: donors retype this into a provider's form.
DAF_GRANT_REFERENCE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"


def daf_grant_purpose(reference_code: str) -> str:
    return f"{DAF_GRANT_FUND_NAME} – research project {reference_code}"
