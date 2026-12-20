"""
Data models for Flydubai Cargo (IATA Prefix 141 - FZ).
"""

from typing import List, Optional
from pydantic import BaseModel, Field


class FZFlightLeg(BaseModel):
    flight_no: str
    origin: str
    destination: str
    segment: str
    flight_date: Optional[str] = None
    departure_time: Optional[str] = None
    arrival_time: Optional[str] = None
    status: Optional[str] = "Confirmed"


class FZMilestone(BaseModel):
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


class FZOverview(BaseModel):
    awb: str
    formatted_awb: str
    booking_ref: Optional[str] = None
    origin: str
    origin_name: Optional[str] = None
    destination: str
    destination_name: Optional[str] = None
    route: str
    pieces: Optional[int] = None
    gross_weight: Optional[str] = None
    volume: Optional[str] = None
    goods_description: Optional[str] = None
    product_name: str = "General Cargo"
    status: str
    latest_activity: str
    latest_station: Optional[str] = None
    latest_time: Optional[str] = None
    track_trace_url: str
    direct_portal_url: str


class FZTrackingResult(BaseModel):
    awb: str
    formatted_awb: str
    carrier: str = "Flydubai Cargo (FZ)"
    carrier_code: str = "FZ"
    carrier_prefix: str = "141"
    overview: FZOverview
    flights: List[FZFlightLeg] = Field(default_factory=list)
    milestones: List[FZMilestone] = Field(default_factory=list)
