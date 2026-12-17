"""
Data models for Korean Air Cargo (IATA Prefix 180 - KE).
"""

from typing import List, Optional
from pydantic import BaseModel, Field


class KoreanFlightLeg(BaseModel):
    flight_no: str
    origin: str
    destination: str
    segment: str
    flight_date: Optional[str] = None
    scheduled_departure: Optional[str] = None
    actual_departure: Optional[str] = None
    scheduled_arrival: Optional[str] = None
    estimated_arrival: Optional[str] = None
    actual_arrival: Optional[str] = None
    departure_time: Optional[str] = None
    arrival_time: Optional[str] = None
    pieces: Optional[str] = None
    weight: Optional[str] = None
    aircraft_type: Optional[str] = None
    flight_type: Optional[str] = None
    status: Optional[str] = "CONFIRMED"


class KoreanMilestone(BaseModel):
    timestamp: Optional[str] = None
    timestamp_utc: Optional[str] = None
    event_code: Optional[str] = None
    code: Optional[str] = None
    status: str
    station: Optional[str] = None
    description: Optional[str] = None
    flight_no: Optional[str] = None
    pieces: Optional[str] = None
    weight: Optional[str] = None
    is_latest: bool = False


class KoreanOverview(BaseModel):
    awb: str
    formatted_awb: str
    origin: str
    destination: str
    route: str
    pieces: Optional[int] = None
    gross_weight: Optional[str] = None
    commodity: Optional[str] = None
    product_name: str = "GEN"
    scc_list: List[str] = Field(default_factory=list)
    status: str
    latest_activity: str
    latest_station: Optional[str] = None
    latest_time: Optional[str] = None
    track_trace_url: str
    direct_portal_url: str


class KoreanTrackingResult(BaseModel):
    awb: str
    formatted_awb: str
    carrier: str = "Korean Air Cargo (KE)"
    carrier_code: str = "KE"
    carrier_prefix: str = "180"
    overview: KoreanOverview
    flights: List[KoreanFlightLeg] = Field(default_factory=list)
    milestones: List[KoreanMilestone] = Field(default_factory=list)
