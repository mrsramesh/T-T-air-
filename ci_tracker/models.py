"""
Data models for China Airlines Cargo (IATA Prefix 297 - CI).
"""

from typing import List, Optional
from pydantic import BaseModel, Field


class CIFlightLeg(BaseModel):
    flight_no: str
    origin: str
    destination: str
    segment: str
    flight_date: Optional[str] = None
    uld_number: Optional[str] = None
    status: Optional[str] = "Confirmed"


class CIMilestone(BaseModel):
    timestamp: Optional[str] = None
    last_updated_time: Optional[str] = None
    event_code: Optional[str] = None
    code: Optional[str] = None
    status: str
    airport: Optional[str] = None
    station: Optional[str] = None
    description: Optional[str] = None
    flight_no: Optional[str] = None
    uld_number: Optional[str] = None
    pieces: Optional[str] = None
    weight: Optional[str] = None
    is_latest: bool = False


class CIOverview(BaseModel):
    awb: str
    formatted_awb: str
    origin: str
    destination: str
    route: str
    pieces: Optional[int] = None
    gross_weight: Optional[str] = None
    volume: Optional[str] = None
    goods_description: Optional[str] = None
    spc: Optional[str] = None
    product_name: str = "General Air Cargo"
    departure_time: Optional[str] = None
    arrival_time: Optional[str] = None
    status: str
    latest_activity: str
    latest_station: Optional[str] = None
    latest_time: Optional[str] = None
    track_trace_url: str
    direct_portal_url: str


class CITrackingResult(BaseModel):
    awb: str
    formatted_awb: str
    carrier: str = "China Airlines Cargo (CI)"
    carrier_code: str = "CI"
    carrier_prefix: str = "297"
    overview: CIOverview
    flights: List[CIFlightLeg] = Field(default_factory=list)
    milestones: List[CIMilestone] = Field(default_factory=list)
