"""Starter library of verticals and use cases, loaded into the database on first start.

Everything here can be edited, extended or deleted later from Reports > Use cases.

Use case kinds
  event  yes/no detection. An event is raised when Qwen answers detected=true with at least
         `min_confidence`.
  kpi    a measured value on a scale (score, count or percentage). An event is raised only when
         `alert_threshold` is set and the value is worse than it (below it when higher is better,
         above it otherwise). Every value is kept in the metadata index for KPI dashboards.

interval_sec: how often the use case is asked per camera (0 = on every snapshot).
"""

VERTICALS = [
    ("general", "General (any scene)", "Questions that fit every camera, whatever it watches"),
    ("road", "Road", "Streets, highways, junctions, tunnels"),
    ("mall", "Mall", "Shopping malls, food courts, retail corridors"),
    ("airport", "Airport", "Terminals, check-in, security, gates, baggage halls"),
    ("park", "Park", "Public parks, gardens, beaches, playgrounds"),
    ("parking", "Parking", "Car parks, garages, drop-off zones"),
    ("construction", "Construction site", "Building sites, yards, industrial work areas"),
]


def _event(uid, vertical, name, question, severity="high", min_conf=0.6, interval=0):
    return {"id": uid, "vertical_id": vertical, "name": name, "kind": "event", "question": question,
            "severity": severity, "min_confidence": min_conf, "interval_sec": interval}


def _kpi(uid, vertical, name, question, lo=0, hi=10, unit=None, higher_is_better=True, threshold=None,
         severity="medium", interval=600):
    return {"id": uid, "vertical_id": vertical, "name": name, "kind": "kpi", "question": question,
            "scale_min": lo, "scale_max": hi, "unit": unit, "higher_is_better": higher_is_better,
            "alert_threshold": threshold, "severity": severity, "interval_sec": interval}


USE_CASES = [
    # ---------------------------------------------------------------- general (any camera)
    _event("abnormal_scene", "general", "Abnormal scene",
           "Is there anything abnormal or dangerous in the scene (fire, smoke, accident, fight, person lying on the ground, "
           "flooding, damage, crowd running)? Say what it is in the reason."),
    _event("aggression", "general", "Aggression", "Is anyone acting aggressively (fighting, pushing, hitting, chasing or threatening someone)?"),
    _event("trip_fall", "general", "Trip / fall", "Has anyone tripped or fallen, or is a person lying or sitting on the ground as if they fell?"),
    # ---------------------------------------------------------------- road
    _event("road_accident", "road", "Road accident", "Is there a traffic accident or collision (damaged or overturned vehicles, debris, people attending a crash)?"),
    _event("wrong_way_driving", "road", "Wrong-way driving", "Is any vehicle driving against the direction of the other traffic?"),
    _event("stalled_vehicle", "road", "Stalled vehicle", "Is a vehicle stopped where it should not be (live lane, hard shoulder, junction) with hazard lights or no driver?", "medium"),
    _event("pedestrian_on_road", "road", "Pedestrian on carriageway", "Is a person walking on the road or highway outside a crossing?"),
    _event("road_congestion", "road", "Road congestion",
           "Is there any congestion on the road (long queues of slow or stopped vehicles)?", "medium"),
    _kpi("congestion_level", "road", "Congestion level", "How congested is the traffic? 0 = free flowing, 10 = standstill.",
         higher_is_better=False, threshold=8, interval=300),
    _kpi("vehicle_count", "road", "Vehicle count", "How many vehicles are visible?", 0, 300, "vehicles", interval=120),
    # ---------------------------------------------------------------- mall
    _event("slip_fall", "mall", "Slip / fall", "Is a person lying or sitting on the floor as if they have fallen?"),
    _event("unattended_bag", "mall", "Unattended bag", "Is there a bag, suitcase or package left with nobody near it?"),
    _event("fight", "mall", "Fight / violence", "Are people fighting, pushing or acting violently?"),
    _event("blocked_exit", "mall", "Blocked fire exit", "Is an emergency exit or fire door blocked by objects?", "medium"),
    _kpi("crowd_density", "mall", "Crowd density", "How crowded is the area? 0 = empty, 10 = packed.",
         higher_is_better=False, threshold=8, interval=300),
    _kpi("queue_length", "mall", "Queue length", "How many people are waiting in a queue?", 0, 100, "people",
         higher_is_better=False, threshold=15, interval=120),
    _kpi("food_court_cleanliness", "mall", "Food court cleanliness", "How clean are the tables and floor? 10 = spotless, 0 = very dirty.",
         threshold=4, interval=600),
    # ---------------------------------------------------------------- airport
    _event("unattended_baggage", "airport", "Unattended baggage", "Is luggage or a bag left alone with no owner nearby?"),
    _event("restricted_area_intrusion", "airport", "Restricted area intrusion", "Is a person inside a restricted area (beyond barriers, airside doors, staff-only zones)?"),
    _event("trolley_obstruction", "airport", "Trolley obstruction", "Are baggage trolleys blocking a walkway, door or escalator?", "low"),
    _kpi("checkin_queue_length", "airport", "Check-in / security queue", "How many people are queuing?", 0, 300, "people",
         higher_is_better=False, threshold=40, interval=120),
    _kpi("gate_crowding", "airport", "Gate crowding", "How crowded is the gate area? 0 = empty, 10 = overcrowded.",
         higher_is_better=False, threshold=8, interval=300),
    # ---------------------------------------------------------------- park
    _kpi("park_cleanliness", "park", "Park cleanliness",
         "How clean is the park? Look for litter on paths and grass, overflowing bins and dumped waste. 10 = spotless, 1 = very dirty.",
         1, 10, interval=600),  # rating only: saved in metadata for the KPI dashboard; set an alert threshold to raise events
    _event("bin_full", "park", "Garbage bin full", "Is any garbage bin full or overflowing?", "medium"),
    _kpi("bin_fill_level", "park", "Bin fill level", "How full are the visible rubbish bins, in percent?", 0, 100, "%",
         higher_is_better=False, threshold=85, interval=600),
    _kpi("visitor_count", "park", "Visitor count", "How many people are visible?", 0, 500, "people", interval=600),
    _event("vandalism", "park", "Vandalism", "Is anyone damaging property, or is there fresh graffiti or broken equipment?", "medium"),
    _event("fire_smoke", "park", "Fire / smoke", "Is there fire or smoke visible?"),
    # ---------------------------------------------------------------- parking
    _event("illegal_parking", "parking", "Illegal parking", "Is a vehicle parked in a no-parking area, fire lane, disabled bay or across two bays?", "medium"),
    _kpi("parking_occupancy", "parking", "Parking occupancy", "What percentage of the visible parking bays are occupied?", 0, 100, "%", interval=300),
    # ---------------------------------------------------------------- construction
    _event("ppe_violation", "construction", "PPE violation", "Is any worker without a hard hat or high-visibility vest?", "medium"),
    _event("danger_zone_entry", "construction", "Danger zone entry", "Is a person standing under a suspended load or next to moving heavy machinery?"),
    _kpi("ppe_compliance", "construction", "PPE compliance", "What percentage of visible workers wear both a hard hat and a high-visibility vest?", 0, 100, "%",
         threshold=80, interval=300),
]
