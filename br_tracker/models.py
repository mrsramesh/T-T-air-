"""
Data models for EVA Air Cargo (IATA Prefix 695 - BR).
"""

from typing import List, Optional
from pydantic import BaseModel, Field


class BRFlightLeg(BaseModel):
    flight_no: str
    origin: str
    destination: str
    segment: str
    departure_date: Optional[str] = None
    departure_time: Optional[str] = None
    arrival_date: Optional[str] = None
    arrival_time: Optional[str] = None
    flight_time: Optional[str] = None
    aircraft_type: Optional[str] = None
    flight_type: Optional[str] = None
    transport_mode: Optional[str] = None
    pieces: Optional[int] = None
    weight: Optional[str] = None
    vehicle: Optional[str] = None
    status: Optional[str] = "Confirmed"


class BRMilestone(BaseModel):
    status: str
    event_code: str
    code: str
    location: Optional[str] = None
    station: Optional[str] = None
    event_time: Optional[str] = None
    gmt_event_time: Optional[str] = None
    timestamp: Optional[str] = None
    flight_no: Optional[str] = None
    departure_date: Optional[str] = None
    departure: Optional[str] = None
    arrival: Optional[str] = None
    vehicle: Optional[str] = None
    pieces: Optional[str] = None
    weight: Optional[str] = None
    description: Optional[str] = None
    is_latest: bool = False


class BRCustomStatus(BaseModel):
    station: Optional[str] = None
    status: Optional[str] = None
    description: Optional[str] = None
    event_time: Optional[str] = None


class BROverview(BaseModel):
    awb: str
    formatted_awb: str
    origin: str
    destination: str
    origin_name: Optional[str] = None
    destination_name: Optional[str] = None
    route: str
    pieces: Optional[int] = None
    gross_weight: Optional[str] = None
    product_name: str = "General Air Cargo"
    status: str
    current_status: Optional[str] = None
    latest_activity: str
    latest_station: Optional[str] = None
    latest_time: Optional[str] = None
    track_trace_url: str
    direct_portal_url: str


class BRTrackingResult(BaseModel):
    awb: str
    formatted_awb: str
    carrier: str = "EVA Air Cargo (BR)"
    carrier_code: str = "BR"
    carrier_prefix: str = "695"
    overview: BROverview
    flights: List[BRFlightLeg] = Field(default_factory=list)
    milestones: List[BRMilestone] = Field(default_factory=list)
    custom_statuses: List[BRCustomStatus] = Field(default_factory=list)
