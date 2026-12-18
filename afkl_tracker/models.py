"""
Data models for KLM / Air France-KLM Cargo (IATA Prefix 074 - KL).
"""

from typing import List, Optional
from pydantic import BaseModel, Field


class AfklFlightLeg(BaseModel):
    flight_no: str
    origin: str
    destination: str
    segment: str
    flight_date: Optional[str] = None
    departure_time: Optional[str] = None
    arrival_time: Optional[str] = None
    pieces: Optional[str] = None
    status: Optional[str] = "CONFIRMED"


class AfklMilestone(BaseModel):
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


class AfklOverview(BaseModel):
    awb: str
    formatted_awb: str
    origin: str
    destination: str
    stops: List[str] = Field(default_factory=list)
    route: str
    pieces: Optional[int] = None
    gross_weight: Optional[str] = None
    volume: Optional[str] = None
    commodity: Optional[str] = None
    shc: Optional[str] = None
    product_name: str = "General"
    status: str
    latest_activity: str
    latest_station: Optional[str] = None
    latest_time: Optional[str] = None
    track_trace_url: str
    direct_portal_url: str


class AfklTrackingResult(BaseModel):
    awb: str
    formatted_awb: str
    carrier: str = "KLM / AFKL Cargo (KL)"
    carrier_code: str = "KL"
    carrier_prefix: str = "074"
    overview: AfklOverview
    flights: List[AfklFlightLeg] = Field(default_factory=list)
    milestones: List[AfklMilestone] = Field(default_factory=list)
