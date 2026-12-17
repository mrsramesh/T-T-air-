"""
Data models for DHL Aviation Cargo (IATA Prefix 615 - QY).
"""

from typing import List, Optional
from pydantic import BaseModel, Field


class DhlFlightLeg(BaseModel):
    flight_no: str
    origin: str
    destination: str
    segment: str
    flight_date: Optional[str] = None
    departure_time: Optional[str] = None
    status: Optional[str] = "Confirmed"


class DhlMilestone(BaseModel):
    timestamp: Optional[str] = None
    timestamp_utc: Optional[str] = None
    event_code: Optional[str] = None
    code: Optional[str] = None
    status: str
    station: Optional[str] = None
    facility: Optional[str] = None
    description: Optional[str] = None
    pieces: Optional[str] = None
    weight: Optional[str] = None
    is_latest: bool = False


class DhlOverview(BaseModel):
    awb: str
    formatted_awb: str
    origin: str
    origin_name: Optional[str] = None
    destination: str
    destination_name: Optional[str] = None
    ppwk_origin: Optional[str] = None
    ppwk_destination: Optional[str] = None
    route: str
    pieces: Optional[int] = None
    gross_weight: Optional[str] = None
    customs_status: Optional[str] = None
    product_name: str = "DHL Aviation Cargo"
    status: str
    latest_activity: str
    latest_station: Optional[str] = None
    latest_time: Optional[str] = None
    track_trace_url: str
    direct_portal_url: str


class DhlTrackingResult(BaseModel):
    awb: str
    formatted_awb: str
    carrier: str = "DHL Aviation Cargo (QY)"
    carrier_code: str = "QY"
    carrier_prefix: str = "615"
    overview: DhlOverview
    flights: List[DhlFlightLeg] = Field(default_factory=list)
    milestones: List[DhlMilestone] = Field(default_factory=list)
