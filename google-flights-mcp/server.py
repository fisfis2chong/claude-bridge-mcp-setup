"""Google Flights MCP (wraps fast-flights). Tool: search_flights."""
import contextlib, sys
from typing import Optional
from mcp.server.fastmcp import FastMCP
from fast_flights import FlightQuery, Passengers, create_query, get_flights

mcp = FastMCP("google-flights")

def _t(d): return f"{d.date[0]:04d}-{d.date[1]:02d}-{d.date[2]:02d} {d.time[0]:02d}:{d.time[1]:02d}"

@mcp.tool()
def search_flights(origin: str, destination: str, depart_date: str,
                   return_date: Optional[str] = None, adults: int = 1,
                   children: int = 0, currency: str = "EUR",
                   max_stops: Optional[int] = None, nonstop_only: bool = False,
                   airlines: Optional[list[str]] = None,
                   cabin: str = "economy", max_results: int = 15) -> dict:
    """Search Google Flights (no API key). origin/destination are IATA codes (TLV, BCN, AGP);
    dates YYYY-MM-DD; return_date makes it round-trip. airlines = IATA codes or alliances.
    max_stops 0 = nonstop (or nonstop_only=true). price = TOTAL for all passengers in the
    given currency (for round trips: the whole round-trip fare). Round-trip results list the OUTBOUND legs; the
    price covers the round trip. Returns itineraries plus an https Google Flights URL."""
    if nonstop_only: max_stops = 0
    want_stops, max_stops = max_stops, None
    legs = [FlightQuery(date=depart_date, from_airport=origin.upper(), to_airport=destination.upper(),
                        max_stops=max_stops, airlines=airlines)]
    if return_date:
        legs.append(FlightQuery(date=return_date, from_airport=destination.upper(), to_airport=origin.upper(),
                                max_stops=max_stops, airlines=airlines))
    q = create_query(flights=legs, seat=cabin, trip="round-trip" if return_date else "one-way",
                     passengers=Passengers(adults=adults, children=children),
                     currency=currency.upper(), language="en-US", max_stops=max_stops)
    url = q.url()
    try:
        res = None
        for attempt in range(3):
            try:
                with contextlib.redirect_stdout(sys.stderr):
                    res = get_flights(q)
                break
            except Exception as e:
                err = e
        if res is None:
            raise err
    except Exception as e:
        return {"error": str(e), "search_url": url}
    out = []
    for r in res:
        f = r.flights
        if want_stops is not None and len(f) - 1 > want_stops: continue
        if len(out) >= max_results: break
        out.append({
            "price": r.price, "currency": currency.upper(),
            "airlines": r.airlines,
            "departure": _t(f[0].departure), "arrival": _t(f[-1].arrival),
            "stops": len(f) - 1,
            "via": [s.to_airport.code for s in f[:-1]],
            "duration_minutes": sum(s.duration for s in f),
            "segments": [f"{s.from_airport.code}->{s.to_airport.code} {_t(s.departure)}-{_t(s.arrival)}" for s in f],
        })
    return {"query": {"origin": origin, "destination": destination, "depart": depart_date,
                      "return": return_date, "adults": adults, "children": children},
            "count": len(out), "results": out, "search_url": url}

if __name__ == "__main__":
    mcp.run()
