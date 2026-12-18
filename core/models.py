"""数据模型"""
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Optional


@dataclass
class FlightPrice:
    platform: str           # ctrip / fliggy / tongcheng / qunar
    from_city: str          # 出发地（三字码）
    to_city: str            # 目的地（三字码）
    depart_date: str        # YYYY-MM-DD
    price: float            # 最低价（含税或裸价，视平台展示）
    airline: str = ""       # 航司
    flight_no: str = ""     # 航班号
    depart_time: str = ""   # HH:MM
    arrive_time: str = ""   # HH:MM
    fetched_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    extra: str = ""         # 备用字段（JSON 字符串等）

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class OneWayQuote(FlightPrice):
    currency: str = "CNY"
    price_basis: str = "selected_one_way_tax"
    source_url: str = ""


@dataclass
class Route:
    from_code: str
    from_name: str
    to_code: str
    to_name: str
    dates: list
    alert_threshold: float = 0
    trip_type: str = "one_way"
    return_dates: list = field(default_factory=list)
    checked_baggage_required: bool = False
    segments: tuple["MultiCitySegment", ...] = ()


@dataclass(frozen=True)
class MultiCitySegment:
    origin: str
    destination: str
    date: str


@dataclass(frozen=True)
class MultiCityLeg:
    flight_no: str
    airline: str
    depart_time: str
    arrive_time: str
    codeshare: bool = False


@dataclass(frozen=True)
class MultiCityQuote:
    platform: str
    price: float
    source_url: str
    legs: tuple[MultiCityLeg, ...]
    currency: str = "CNY"
    price_basis: str = "page_multicity_total"
    fetched_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    checked_baggage: tuple[dict, ...] = ()


@dataclass
class RoundTripQuote(FlightPrice):
    return_date: str = ""
    currency: str = "CNY"
    price_basis: str = "product_round_trip_tax"
    source_url: str = ""
    baggage_offer: dict = field(default_factory=dict)
    return_flight_no: str = ""
    return_depart_time: str = ""
