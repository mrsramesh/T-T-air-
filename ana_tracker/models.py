"""
Data models for ANA Cargo (IATA Prefix 205 - NH).
"""

from typing import List, Optional
from pydantic import BaseModel, Field


class AnaFlightLeg(BaseModel):
    flight_no: str
    origin: str
    destination: str
    segment: str
    flight_date: Optional[str] = None
    departure_time: Optional[str] = None
    arrival_time: Optional[str] = None
    pieces: Optional[str] = None
    status: Optional[str] = "Confirmed"


class AnaMilestone(BaseModel):
    timestamp: Optional[str] = None
    event_code: Optional[str] = None
    code: Optional[str] = None
    status: str
    station: Optional[str] = None
    description: Optional[str] = None
    flight_no: Optional[str] = None
    pieces: Optional[str] = None
    is_latest: bool = False


class AnaOverview(BaseModel):
    awb: str
    formatted_awb: str
    origin: str
    destination: str
    route: str
    stops: List[str] = Field(default_factory=list)
    pieces: Optional[int] = None
    gross_weight: Optional[str] = None
    volume: Optional[str] = None
    product_name: str = "GEN"
    special_handling_code: Optional[str] = None
    shipment_description: Optional[str] = None
    shipper_name: Optional[str] = None
    consignee_name: Optional[str] = None
    status: str
    latest_activity: str
    latest_station: Optional[str] = None
    latest_time: Optional[str] = None
    track_trace_url: str
    direct_portal_url: str


class AnaTrackingResult(BaseModel):
    awb: str
    formatted_awb: str
    carrier: str = "ANA Cargo (NH)"
    carrier_code: str = "NH"
    carrier_prefix: str = "205"
    overview: AnaOverview
    flights: List[AnaFlightLeg] = Field(default_factory=list)
    milestones: List[AnaMilestone] = Field(default_factory=list)
