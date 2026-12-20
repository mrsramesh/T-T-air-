"""
Data models for Japan Airlines Cargo (IATA Prefix 131 - JL).
"""

from typing import List, Optional
from pydantic import BaseModel, Field


class JLFlightLeg(BaseModel):
    flight_no: str
    origin: str
    destination: str
    segment: str
    flight_date: Optional[str] = None
    uld_number: Optional[str] = None
    status: Optional[str] = "Confirmed"


class JLMilestone(BaseModel):
    timestamp: Optional[str] = None
    date: Optional[str] = None
    time: Optional[str] = None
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


class JLOverview(BaseModel):
    awb: str
    formatted_awb: str
    origin: str
    destination: str
    route: str
    pieces: Optional[int] = None
    gross_weight: Optional[str] = None
    spc: Optional[str] = None
    product_name: str = "General Air Cargo"
    status: str
    latest_activity: str
    latest_station: Optional[str] = None
    latest_time: Optional[str] = None
    track_trace_url: str
    direct_portal_url: str


class JLTrackingResult(BaseModel):
    awb: str
    formatted_awb: str
    carrier: str = "Japan Airlines Cargo (JL)"
    carrier_code: str = "JL"
    carrier_prefix: str = "131"
    overview: JLOverview
    flights: List[JLFlightLeg] = Field(default_factory=list)
    milestones: List[JLMilestone] = Field(default_factory=list)
