"""Customer and Messenger session Pydantic schemas."""

from pydantic import BaseModel, Field, field_validator


def normalize_bengali_digits(text: str) -> str:
    """Convert Bengali numerals (০-৯) into ASCII digits (0-9)."""
    table = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
    return text.translate(table)


class CustomerDetailsInput(BaseModel):
    """Validated customer contact and delivery details."""

    customer_name: str = Field(min_length=2, max_length=200)
    phone: str = Field(min_length=11, max_length=20)
    district: str = Field(min_length=2, max_length=100)
    upazila: str = Field(min_length=2, max_length=100)
    full_address: str = Field(min_length=5, max_length=500)

    @field_validator("phone")
    @classmethod
    def validate_bd_phone(cls, value: str) -> str:
        """Normalize Bengali numerals and validate Bangladesh mobile format."""
        cleaned = normalize_bengali_digits(value).strip().replace(" ", "").replace("-", "")
        if cleaned.startswith("+88"):
            cleaned = cleaned[3:]
        elif cleaned.startswith("88") and len(cleaned) == 13:
            cleaned = cleaned[2:]
        if len(cleaned) != 11 or not cleaned.startswith("01") or not cleaned[2].isdigit():
            raise ValueError("Invalid Bangladesh mobile number; expected 01XXXXXXXXX.")
        if cleaned[2] not in {"3", "4", "5", "6", "7", "8", "9"}:
            raise ValueError("Invalid Bangladesh operator prefix.")
        return cleaned
