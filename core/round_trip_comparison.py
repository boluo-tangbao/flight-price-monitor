"""Compare offers from one collection round for one round-trip itinerary."""
from copy import deepcopy
import re

from .airlines import airline_name, round_trip_airlines
from .baggage import baggage_total, checked_baggage_labels, requires_baggage_purchase
from .collection import result_summary, valid_round_trip
from .collection_trace import safe_public_url
from .flight_ranking import itinerary_time_key


_RULE_WORDS = re.compile(
    r"(?:[0-9.,，、 ¥（）×x]|kg|公斤|千克|件|托运|行李|票价已含|加购|待确认|"
    r"无免费|不含免费|每人|每件|总重|不超过|限重|最多|额度|额)+", re.I)


def _export_rule(text):
    if (text and len(text) <= 80 and _RULE_WORDS.fullmatch(text)
            and not re.search(r"\d{6,}", text)):
        return text
    return None


def cloud_comparison_report(report, run_id):
    exported = deepcopy(report)
    exported["run_id"] = run_id
    for row in exported["ranked_ticket"]:
        # All ranking subsets refer to these same copied rows.
        row["source_url"] = safe_public_url(row["source_url"])
        row["outbound_airline"] = airline_name(row["flight_no"])
        row["fare_baggage_rule"] = _export_rule(row["fare_baggage_rule"])
        for direction, label in row["checked_baggage"].items():
            if not _export_rule(label):
                row["checked_baggage"][direction] = label.partition("（")[0]
    return exported


def comparison_settings(config, registry, override_platforms=None):
    settings = config.get("comparison") or {}
    selected = (override_platforms if override_platforms is not None
                else settings.get("platforms", config.get("platforms")))
    if not isinstance(selected, (list, tuple)) or not selected:
        raise ValueError("comparison.platforms must be a non-empty list")
    for name in selected:
        if not isinstance(name, str) or name not in registry:
            raise ValueError(f"Unknown platform in the comparison list: {name!r}")
    crawler = dict(config.get("crawler") or {})
    crawler.update(settings.get("crawler") or {})
    crawler.update(round_trip_fare_details=True, ctrip_keep_list_quotes=True,
                   tongcheng_round_trip_fare_details=True,
                   tongcheng_keep_list_quotes=True)
    return list(dict.fromkeys(selected)), crawler


def validate_comparison_route(routes):
    if len(routes) != 1 or len(routes[0].dates) != 1 or len(routes[0].return_dates) != 1:
        raise ValueError("Specify one round-trip itinerary with one departure date and one return date")


def compare_round_trips(route, depart, back, results):
    """Accept the same FetchResult contract from any round-trip provider.

    Each provider is queried for one adult in economy. An adapter must only
    mark a fare verified after confirming that scope and both baggage legs.
    The ticket-price ranking retains all valid rows. The strict ranking only
    includes fares with checked baggage already included on both legs.
    """
    ticket_prices, ranked, pending, platforms = [], [], [], {}
    for platform, result in results.items():
        ticket_count = 0
        verified_count = pending_count = rejected_count = purchase_required_count = 0
        for quote in result.prices:
            if not valid_round_trip(quote, platform, route.from_code, route.to_code, depart, back):
                rejected_count += 1
                continue
            offer = quote.baggage_offer or {}
            cabin = offer.get("cabin")
            purchase_required = requires_baggage_purchase(quote)
            total = (baggage_total(quote)
                     if not purchase_required and cabin == "economy"
                     and quote.flight_no and quote.return_flight_no else None)
            row = {
                "platform": platform, "flight_no": quote.flight_no,
                "return_flight_no": quote.return_flight_no, **round_trip_airlines(quote),
                "depart_time": quote.depart_time,
                "return_depart_time": quote.return_depart_time,
                "ticket_price_cny": quote.price, "price_basis": quote.price_basis,
                "checked_baggage": checked_baggage_labels(quote),
                "checked_baggage_status": ("purchase_required" if purchase_required else
                                            "included" if total is not None else "unverified"),
                "fare_baggage_rule": offer.get("fare_rule"),
                "cabin_verified": cabin == "economy",
                "total_with_baggage_cny": total,
                "within_budget": total <= route.alert_threshold if total is not None and route.alert_threshold else None,
                "fetched_at": quote.fetched_at, "source_url": quote.source_url,
            }
            ticket_prices.append(row)
            ticket_count += 1
            if purchase_required:
                purchase_required_count += 1
                continue
            if total is None:
                pending.append(row)
                pending_count += 1
            else:
                ranked.append(row)
                verified_count += 1
        summary = result_summary(result, platform, route.from_code, route.to_code, depart, back)
        ticket_status = "no_quote_collected"
        if ticket_count:
            ticket_status = ("reference_only" if ticket_count == summary["data"]["calendar_references"]
                             else "available")
        elif result.status == "empty":
            ticket_status = "unavailable"
        platforms[platform] = {"status": result.status, "evidence": result.evidence, **summary,
                               "ticket_status": ticket_status,
                               "ticket_quotes": ticket_count,
                               "verified_quotes": verified_count, "pending_quotes": pending_count,
                               "rejected_quotes": rejected_count,
                               "excluded_baggage_purchase_required": purchase_required_count}

    def tie_break(row):
        return (itinerary_time_key(row["depart_time"], row["return_depart_time"]),
                row["platform"], row["flight_no"], row["return_flight_no"])

    ranked.sort(key=lambda row: (row["total_with_baggage_cny"], *tie_break(row)))
    ticket_prices.sort(key=lambda row: (row["ticket_price_cny"], *tie_break(row)))
    pending.sort(key=lambda row: (row["ticket_price_cny"], *tie_break(row)))
    best_total = ranked[0]["total_with_baggage_cny"] if ranked else None
    best = [row for row in ranked if row["total_with_baggage_cny"] == best_total]
    unresolved = [row for row in pending
                  if best_total is None or row["ticket_price_cny"] <= best_total]
    incomplete = [name for name, details in platforms.items()
                  if details["execution"] != "completed" or not details["verified_quotes"]]
    return {
        "itinerary": {"origin": route.from_code, "destination": route.to_code,
                      "depart": depart, "return": back, "adults": 1, "cabin": "economy",
                      "budget_cny": route.alert_threshold, "checked_baggage": "both_directions",
                      "checked_baggage_included_in_fare": True},
        "platforms": platforms,
        "best_verified": best,
        "ranked_verified": ranked,
        "ranked_ticket": ticket_prices,
        "pending_baggage": pending,
        "platforms_without_complete_comparison": incomplete,
        "pending_at_or_below_best_total": unresolved,
        "comparison_status": ("no_verified_quote" if not best else
                              "verified_leader_with_gaps" if incomplete or unresolved else
                              "best_of_checked_quotes"),
    }
