"""
Data models for United Cargo (IATA Prefix 016 - UA).
"""

from typing import List, Optional
from pydantic import BaseModel, Field


class UnitedFlightLeg(BaseModel):
    flight_no: str
    origin: str
    destination: str
    segment: str
    flight_date: Optional[str] = None
    departure_time: Optional[str] = None
    arrival_time: Optional[str] = None
    pieces: Optional[str] = None
    weight: Optional[str] = None
    status: Optional[str] = "Confirmed"


class UnitedMilestone(BaseModel):
    timestamp: Optional[str] = None
    event_code: Optional[str] = None
    code: Optional[str] = None
    status: str
    station: Optional[str] = None
    description: Optional[str] = None
    flight_no: Optional[str] = None
    pieces: Optional[str] = None
    weight: Optional[str] = None
    is_latest: bool = False


class UnitedOverview(BaseModel):
    awb: str
    formatted_awb: str
    confirmation_number: Optional[str] = None
    origin: str
    destination: str
    route: str
    pieces: Optional[int] = None
    gross_weight: Optional[str] = None
    chargeable_weight: Optional[str] = None
    volume: Optional[str] = None
    service: Optional[str] = None
    nature_of_goods: Optional[str] = None
    product_name: str = "EXPRESS FREIGHT"
    status: str
    latest_activity: str
    latest_station: Optional[str] = None
    latest_time: Optional[str] = None
    track_trace_url: str
    direct_portal_url: str


class UnitedTrackingResult(BaseModel):
    awb: str
    formatted_awb: str
    carrier: str = "United Cargo (UA)"
    carrier_code: str = "UA"
    carrier_prefix: str = "016"
    overview: UnitedOverview
    flights: List[UnitedFlightLeg] = Field(default_factory=list)
    milestones: List[UnitedMilestone] = Field(default_factory=list)
