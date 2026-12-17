"""
Data models for Ethiopian Airlines Cargo (IATA Prefix 071 - ET).
"""

from typing import List, Optional
from pydantic import BaseModel, Field


class EthiopianFlightLeg(BaseModel):
    flight_no: str
    origin: str
    destination: str
    segment: str
    flight_date: Optional[str] = None
    departure_time: Optional[str] = None
    arrival_time: Optional[str] = None
    status: Optional[str] = "Confirmed"


class EthiopianMilestone(BaseModel):
    timestamp: Optional[str] = None
    event_code: Optional[str] = None
    code: Optional[str] = None
    status: str
    station: Optional[str] = None
    description: Optional[str] = None
    pieces: Optional[str] = None
    weight: Optional[str] = None
    volume: Optional[str] = None
    is_latest: bool = False


class EthiopianOverview(BaseModel):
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


class EthiopianTrackingResult(BaseModel):
    awb: str
    formatted_awb: str
    carrier: str = "Ethiopian Airlines Cargo (ET)"
    carrier_code: str = "ET"
    carrier_prefix: str = "071"
    overview: EthiopianOverview
    flights: List[EthiopianFlightLeg] = Field(default_factory=list)
    milestones: List[EthiopianMilestone] = Field(default_factory=list)
