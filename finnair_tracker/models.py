"""
Data models for Finnair Cargo (IATA Prefix 105 - AY).
"""

from typing import List, Optional
from pydantic import BaseModel, Field


class FinnairFlightLeg(BaseModel):
    flight_no: str
    origin: str
    destination: str
    segment: str
    flight_date: Optional[str] = None
    departure_time: Optional[str] = None
    arrival_time: Optional[str] = None
    status: Optional[str] = "Confirmed"


class FinnairMilestone(BaseModel):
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


class FinnairOverview(BaseModel):
    awb: str
    formatted_awb: str
    jrn_no: Optional[str] = None
    origin: str
    origin_name: Optional[str] = None
    destination: str
    destination_name: Optional[str] = None
    route: str
    pieces: Optional[int] = None
    gross_weight: Optional[str] = None
    volume: Optional[str] = None
    commodity: Optional[str] = None
    product_name: str = "General Cargo"
    status: str
    latest_activity: str
    latest_station: Optional[str] = None
    latest_time: Optional[str] = None
    track_trace_url: str
    direct_portal_url: str


class FinnairTrackingResult(BaseModel):
    awb: str
    formatted_awb: str
    carrier: str = "Finnair Cargo (AY)"
    carrier_code: str = "AY"
    carrier_prefix: str = "105"
    overview: FinnairOverview
    flights: List[FinnairFlightLeg] = Field(default_factory=list)
    milestones: List[FinnairMilestone] = Field(default_factory=list)
