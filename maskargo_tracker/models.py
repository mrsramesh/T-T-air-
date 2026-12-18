"""
Data models for MASkargo / Malaysia Airlines Cargo (IATA Prefix 232 - MH).
"""

from typing import List, Optional
from pydantic import BaseModel, Field


class MaskargoFlightLeg(BaseModel):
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


class MaskargoMilestone(BaseModel):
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


class MaskargoOverview(BaseModel):
    awb: str
    formatted_awb: str
    origin: str
    origin_name: Optional[str] = None
    destination: str
    destination_name: Optional[str] = None
    stops: List[str] = Field(default_factory=list)
    route: str
    pieces: Optional[int] = None
    gross_weight: Optional[str] = None
    volume: Optional[str] = None
    product_name: str = "MASkargo General Cargo"
    status: str
    latest_activity: str
    latest_station: Optional[str] = None
    latest_time: Optional[str] = None
    track_trace_url: str
    direct_portal_url: str


class MaskargoTrackingResult(BaseModel):
    awb: str
    formatted_awb: str
    carrier: str = "MASkargo (MH)"
    carrier_code: str = "MH"
    carrier_prefix: str = "232"
    overview: MaskargoOverview
    flights: List[MaskargoFlightLeg] = Field(default_factory=list)
    milestones: List[MaskargoMilestone] = Field(default_factory=list)
