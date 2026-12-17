"""
Data models for LOT Polish Airlines Cargo (IATA Prefix 080 - LO).
"""

from typing import List, Optional
from pydantic import BaseModel, Field


class LotFlightLeg(BaseModel):
    flight_no: str
    origin: str
    destination: str
    segment: str
    flight_date: Optional[str] = None
    departure_time: Optional[str] = None
    arrival_time: Optional[str] = None
    pieces: Optional[str] = None
    weight: Optional[str] = None
    volume: Optional[str] = None
    transport_mode: str = "Air"
    alloc: Optional[str] = None
    status: Optional[str] = "Confirmed"


class LotMilestone(BaseModel):
    timestamp: Optional[str] = None
    date: Optional[str] = None
    time: Optional[str] = None
    event_code: Optional[str] = None
    code: Optional[str] = None
    status: str
    station: Optional[str] = None
    description: Optional[str] = None
    details: Optional[str] = None
    flight_no: Optional[str] = None
    pieces: Optional[str] = None
    weight: Optional[str] = None
    is_latest: bool = False


class LotOverview(BaseModel):
    awb: str
    formatted_awb: str
    origin: str
    destination: str
    route: str
    pieces: Optional[int] = None
    gross_weight: Optional[str] = None
    volume: Optional[str] = None
    product_name: str = "General Air Cargo"
    status: str
    latest_activity: str
    latest_station: Optional[str] = None
    latest_time: Optional[str] = None
    track_trace_url: str
    direct_portal_url: str


class LotTrackingResult(BaseModel):
    awb: str
    formatted_awb: str
    carrier: str = "LOT Polish Airlines Cargo (LO)"
    carrier_code: str = "LO"
    carrier_prefix: str = "080"
    overview: LotOverview
    flights: List[LotFlightLeg] = Field(default_factory=list)
    milestones: List[LotMilestone] = Field(default_factory=list)
