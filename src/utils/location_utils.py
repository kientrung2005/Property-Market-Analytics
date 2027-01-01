import re
import unicodedata


PROVINCE_GROUPS = {
    "Hà Nội": (),
    "Cao Bằng": (),
    "Tuyên Quang": ("Hà Giang",),
    "Điện Biên": (),
    "Lai Châu": (),
    "Sơn La": (),
    "Lào Cai": ("Yên Bái",),
    "Thái Nguyên": ("Bắc Kạn",),
    "Lạng Sơn": (),
    "Quảng Ninh": (),
    "Bắc Ninh": ("Bắc Giang",),
    "Phú Thọ": ("Vĩnh Phúc", "Hòa Bình"),
    "Hải Phòng": ("Hải Dương",),
    "Hưng Yên": ("Thái Bình",),
    "Ninh Bình": ("Hà Nam", "Nam Định"),
    "Thanh Hóa": (),
    "Nghệ An": (),
    "Hà Tĩnh": (),
    "Quảng Trị": ("Quảng Bình",),
    "Huế": ("Thừa Thiên Huế",),
    "Đà Nẵng": ("Quảng Nam",),
    "Quảng Ngãi": ("Kon Tum",),
    "Gia Lai": ("Bình Định",),
    "Khánh Hòa": ("Ninh Thuận",),
    "Đắk Lắk": ("Phú Yên",),
    "Lâm Đồng": ("Đắk Nông", "Bình Thuận"),
    "Đồng Nai": ("Bình Phước",),
    "Hồ Chí Minh": ("Bình Dương", "Bà Rịa - Vũng Tàu"),
    "Tây Ninh": ("Long An",),
    "Đồng Tháp": ("Tiền Giang",),
    "Vĩnh Long": ("Bến Tre", "Trà Vinh"),
    "An Giang": ("Kiên Giang",),
    "Cần Thơ": ("Hậu Giang", "Sóc Trăng"),
    "Cà Mau": ("Bạc Liêu",),
}


def province_key(value: str) -> str:
    value = unicodedata.normalize("NFKD", value.casefold().strip()).replace("đ", "d")
    value = "".join(character for character in value if not unicodedata.combining(character))
    value = re.sub(r"^(?:tinh|thanh pho|tp)\.?\s*", "", value)
    return re.sub(r"[^a-z0-9]", "", value)


PROVINCE_ALIASES = {
    province_key(name): province
    for province, former_names in PROVINCE_GROUPS.items()
    for name in (province, *former_names)
}
PROVINCE_ALIASES.update({"hcm": "Hồ Chí Minh", "saigon": "Hồ Chí Minh"})


def normalize_province(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    return PROVINCE_ALIASES.get(province_key(value))


def normalize_admin(value: object, kind: str) -> str | None:
    if not isinstance(value, str):
        return None
    value = re.sub(r"\s+", " ", unicodedata.normalize("NFC", value)).strip()
    prefixes = {
        "ward": ((r"phường\s+|p\.\s*|p\s+", "Phường "), (r"xã\s+|x\.\s*|x\s+", "Xã "),
                 (r"thị trấn\s+|tt\.\s*", "Thị trấn "), (r"đặc khu\s+", "Đặc khu ")),
        "district": ((r"quận\s+|q\.\s*|q\s+", "Quận "), (r"huyện\s+|h\.\s*|h\s+", "Huyện "),
                     (r"thị xã\s+|tx\.\s*", "Thị xã "), (r"thành phố\s+|tp\.\s*|tp\s+", "Thành phố ")),
    }
    for pattern, label in prefixes.get(kind, ()):
        if match := re.match(rf"^(?:{pattern})(.+)$", value, re.IGNORECASE):
            name = re.sub(r"\s*\((?:cũ|mới)\)\s*$", "", match[1], flags=re.IGNORECASE).strip()
            return label + name if name else None
    return None
