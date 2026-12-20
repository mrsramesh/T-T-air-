"""
Data models for Cargo Digital Factory / Pathfinder (46 Airlines).
"""

from typing import List, Optional
from pydantic import BaseModel, Field


class PFFlightLeg(BaseModel):
    line: Optional[int] = None
    carrier: Optional[str] = None
    flight_no: str
    origin: str
    dest: str
    segment: str
    flight_date: Optional[str] = None
    departure_date: Optional[str] = None
    arrival_date: Optional[str] = None
    loc_departure_date: Optional[str] = None
    loc_arrival_date: Optional[str] = None
    gmt_departure_date: Optional[str] = None
    gmt_arrival_date: Optional[str] = None
    aircraft_type: Optional[str] = None
    pieces: Optional[str] = None
    weight: Optional[str] = None


class PFMilestone(BaseModel):
    status: str
    event_code: str
    code: str
    airport: Optional[str] = None
    station: Optional[str] = None
    carrier: Optional[str] = None
    event_date: Optional[str] = None
    event_date_utc: Optional[str] = None
    timestamp: Optional[str] = None
    pieces: Optional[str] = None
    weight: Optional[str] = None
    volume: Optional[str] = None
    uld_number: Optional[str] = None
    issue_code: Optional[str] = None
    discrepancy: Optional[str] = None
    flight_no: Optional[str] = None
    description: Optional[str] = None
    is_latest: bool = False


class PFRouteStation(BaseModel):
    station: str
    rcs: Optional[str] = None
    dep: Optional[str] = None
    rcf: Optional[str] = None
    nfd: Optional[str] = None
    dlv: Optional[str] = None


class PFOverview(BaseModel):
    awb: str
    formatted_awb: str
    prefix: str
    serial: str
    origin: str
    dest: str
    route: str
    pieces: Optional[int] = None
    weight: Optional[str] = None
    volume: Optional[str] = None
    agent: Optional[str] = None
    sales_region: Optional[str] = None
    product_name: str = "General Air Cargo"
    status: str
    latest_activity: str
    latest_station: Optional[str] = None
    latest_time: Optional[str] = None
    track_trace_url: str
    direct_portal_url: str


class PFTrackingResult(BaseModel):
    awb: str
    formatted_awb: str
    carrier: str
    carrier_code: str
    carrier_prefix: str
    overview: PFOverview
    flights: List[PFFlightLeg] = Field(default_factory=list)
    milestones: List[PFMilestone] = Field(default_factory=list)
    routes: List[PFRouteStation] = Field(default_factory=list)
