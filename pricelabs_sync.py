#!/usr/bin/env python3
"""
PriceLabs Dynamic Pricing & Cleaner Turnover Calendar Automation
================================================================
Automates the extraction of PriceLabs dynamic pricing and minimum stay rules
PLUS real-time booked/blocked dates from Airbnb's iCalendar (.ics) feed AND
owner/direct bookings from direct_bookings.json for Mammoth Charm LLC. Builds:
  1. Three RFC 5545 compliant iCalendar (.ics) feeds (Standard, Discounted, Direct Bookings)
  2. Two interactive guest HTML monthly calendar grids (calendar.html & calendar_discounted.html)
  3. One dedicated read-only Cleaning Schedule dashboard (calendar_cleaner.html)

Author: Mammoth Charm LLC Operations
Version: 4.4.1 (Uses direct_bookings.json, calendar_cleaner.html, and 'Cleaning Schedule' title)
"""

import os
import sys
import re
import json
import logging
from datetime import datetime, timedelta
from typing import List, Dict, Any, Tuple, Set

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("pricelabs_sync")

# ---------------------------------------------------------------------------
# Configuration & Environment
# ---------------------------------------------------------------------------
PRICELABS_API_KEY = os.getenv("PRICELABS_API_KEY", "")
PRICELABS_LISTING_ID = os.getenv("PRICELABS_LISTING_ID", "1089448089629471493")
PRICELABS_PMS_NAME = os.getenv("PRICELABS_PMS_NAME", "airbnb")

AIRBNB_ICAL_URL = os.getenv("AIRBNB_ICAL_URL", "").strip()
VRBO_ICAL_URL = os.getenv("VRBO_ICAL_URL", "").strip()

PUBLIC_DIR = "docs"
MANUAL_BOOKINGS_FILE = "direct_bookings.json"
RESERVATION_OVERRIDES_FILE = "reservation_overrides.json"
RESERVATIONS_SNAPSHOT_FILE = "reservations_snapshot.json"
ICAL_LINKS_FILE = "ical_links.json"
CLEANING_STATUS_FILE = os.path.join(PUBLIC_DIR, "cleaning_status.json")
LEGACY_CLEANING_STATUS_FILE = "cleaning_status.json"
PRICING_SETTINGS_FILE = "pricing_settings.json"
OUTPUT_DIRECT_BOOKINGS_ICS = os.path.join(PUBLIC_DIR, "direct_bookings.ics")

OUTPUT_STANDARD_FILENAME = os.path.join(PUBLIC_DIR, os.getenv("OUTPUT_ICS_FILENAME", "pricelabs_pricing.ics"))
OUTPUT_DISCOUNTED_FILENAME = os.path.join(PUBLIC_DIR, os.getenv("OUTPUT_DISCOUNTED_ICS_FILENAME", "pricelabs_discounted.ics"))

OUTPUT_STANDARD_HTML = os.path.join(PUBLIC_DIR, "calendar.html")
OUTPUT_DISCOUNTED_HTML = os.path.join(PUBLIC_DIR, "calendar_discounted.html")
OUTPUT_CLEANER_HTML = os.path.join(PUBLIC_DIR, "calendar_cleaner.html")
OUTPUT_RESERVATIONS_HTML = os.path.join(PUBLIC_DIR, "reservations.html")
OUTPUT_PRICING_HTML = os.path.join(PUBLIC_DIR, "pricing.html")

TIMEZONE_STR = "America/Los_Angeles"
DEFAULT_CHECKIN_TIME = "16:00"
DEFAULT_CHECKOUT_TIME = "10:00"
DEFAULT_DIRECT_DISCOUNT_PCT = 15
DISCOUNT_MULTIPLIER = 1.0 - (DEFAULT_DIRECT_DISCOUNT_PCT / 100.0)
CLEANING_FEE = 250          # $250 flat cleaning fee per stay

WEB3FORMS_ACCESS_KEY = "323b43c5-dc22-4126-b48a-add7e5609c26"


# ---------------------------------------------------------------------------
# Perpetual US Federal Holiday Calculator
# ---------------------------------------------------------------------------
def calculate_us_holidays(year: int) -> Dict[str, str]:
    def nth_weekday(month: int, weekday: int, n: int) -> str:
        first_day = datetime(year, month, 1).date()
        offset = (weekday - first_day.weekday()) % 7
        day = 1 + offset + (n - 1) * 7
        return f"{year}-{month:02d}-{day:02d}"

    def last_weekday(month: int, weekday: int) -> str:
        next_month = datetime(year + 1, 1, 1).date() if month == 12 else datetime(year, month + 1, 1).date()
        last_day = next_month - timedelta(days=1)
        offset = (last_day.weekday() - weekday) % 7
        return (last_day - timedelta(days=offset)).strftime("%Y-%m-%d")

    return {
        f"{year}-01-01": "New Year's Day",
        nth_weekday(1, 0, 3): "MLK Jr. Day",
        nth_weekday(2, 0, 3): "Presidents' Day",
        last_weekday(5, 0): "Memorial Day",
        f"{year}-06-19": "Juneteenth",
        f"{year}-07-04": "4th of July",
        nth_weekday(9, 0, 1): "Labor Day",
        nth_weekday(10, 0, 2): "Columbus Day",
        f"{year}-11-11": "Veterans Day",
        nth_weekday(11, 3, 4): "Thanksgiving",
        f"{year}-12-25": "Christmas Day",
    }


def load_pricing_settings(filepath: str = PRICING_SETTINGS_FILE) -> float:
    pct = float(DEFAULT_DIRECT_DISCOUNT_PCT)
    if not os.path.exists(filepath):
        logger.info(f"No {filepath} found. Using default Direct Rate discount ({DEFAULT_DIRECT_DISCOUNT_PCT}%).")
        return pct
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and "direct_discount_pct" in data:
            val = float(data["direct_discount_pct"])
            if 0.0 <= val <= 90.0:
                pct = val
                logger.info(f"Loaded Direct Rate discount from {filepath}: {pct}% off.")
    except Exception as e:
        logger.warning(f"Failed to read {filepath} ({e}). Using default {DEFAULT_DIRECT_DISCOUNT_PCT}%.")
    return pct


# ---------------------------------------------------------------------------
# 0A. Manual Direct Bookings Loader & ICS Builder (direct_bookings.json)
# ---------------------------------------------------------------------------
def load_manual_bookings(filepath: str = MANUAL_BOOKINGS_FILE) -> Tuple[Set[str], List[Dict[str, str]]]:
    manual_blocked_dates: Set[str] = set()
    manual_blocks: List[Dict[str, str]] = []

    if not os.path.exists(filepath):
        logger.info(f"No {filepath} found. Starting with 0 manual bookings.")
        return manual_blocked_dates, manual_blocks

    try:
        with open(filepath, "r", encoding="utf-8") as f:
            raw_list = json.load(f)
        if not isinstance(raw_list, list):
            return manual_blocked_dates, manual_blocks

        for item in raw_list:
            s_str = item.get("start", "")
            e_str = item.get("end", "")
            label = item.get("label", "Direct Booking")
            stay_type = item.get("type", "Direct")
            stay_id = str(item.get("id") or f"{s_str}_{e_str}")
            try:
                s_date = datetime.strptime(s_str, "%Y-%m-%d").date()
                e_date = datetime.strptime(e_str, "%Y-%m-%d").date()
                if e_date <= s_date:
                    continue
                manual_blocks.append({
                    "id": stay_id,
                    "res_key": f"manual:{stay_id}",
                    "start": s_str,
                    "end": e_str,
                    "orig_start": s_str,
                    "orig_end": e_str,
                    "checkin_time": DEFAULT_CHECKIN_TIME,
                    "checkout_time": DEFAULT_CHECKOUT_TIME,
                    "label": label,
                    "type": stay_type,
                    "modified": False,
                })
                curr = s_date
                while curr < e_date:
                    manual_blocked_dates.add(curr.strftime("%Y-%m-%d"))
                    curr += timedelta(days=1)
            except ValueError:
                continue

        manual_blocks.sort(key=lambda x: (x["start"], x["end"]))
        logger.info(f"Loaded {len(manual_blocks)} manual stays ({len(manual_blocked_dates)} nights) from {filepath}.")
    except Exception as e:
        logger.warning(f"Failed to read {filepath}: {e}")

    return manual_blocked_dates, manual_blocks


def build_direct_bookings_ics(manual_blocks: List[Dict[str, str]]) -> str:
    now_utc = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Mammoth Charm LLC//Direct Bookings Admin//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Mammoth Charm Direct Bookings",
        f"X-WR-TIMEZONE:{TIMEZONE_STR}"
    ]
    for idx, b in enumerate(manual_blocks):
        s_obj = datetime.strptime(b["start"], "%Y-%m-%d").date()
        e_obj = datetime.strptime(b["end"], "%Y-%m-%d").date()
        dtstart = s_obj.strftime("%Y%m%d")
        dtend = e_obj.strftime("%Y%m%d")
        summary = "Reserved"
        uid = f"direct-{dtstart}-{dtend}-{idx}@mammothcharm.com"
        lines.extend([
            "BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{now_utc}",
            f"DTSTART;VALUE=DATE:{dtstart}", f"DTEND;VALUE=DATE:{dtend}",
            f"SUMMARY:{summary}", "STATUS:CONFIRMED", "TRANSP:OPAQUE", "END:VEVENT"
        ])
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def merge_airbnb_and_manual_blocks(
    ota_blocks: List[Dict[str, Any]],
    manual_blocks: List[Dict[str, Any]],
    manual_blocked_dates: Set[str]
) -> List[Dict[str, Any]]:
    combined: List[Dict[str, Any]] = list(manual_blocks)
    occupied: Set[str] = set(manual_blocked_dates)

    # Process verified reservations (Airbnb with code, Vrbo, or modified stays) BEFORE
    # generic uncoded "Airbnb (Not available)" blocks so iCal echoes never split a real stay.
    prioritized_ota = sorted(
        ota_blocks,
        key=lambda x: (
            1 if x.get("is_not_available") else 0,
            0 if x.get("modified") else 1,
            x["start"],
            x["end"],
        )
    )

    for ob in prioritized_ota:
        s_date = datetime.strptime(ob["start"], "%Y-%m-%d").date()
        e_date = datetime.strptime(ob["end"], "%Y-%m-%d").date()
        ob_label = ob.get("label", "STR App Booking")
        ob_type = ob.get("type", "STR Apps")
        ob_code = ob.get("code", "")
        ob_url = ob.get("url", "")
        ob_res_key = ob.get("res_key", "")
        ob_modified = bool(ob.get("modified", False))
        ob_orig_start = ob.get("orig_start", ob["start"])
        ob_orig_end = ob.get("orig_end", ob["end"])
        ob_checkin_time = ob.get("checkin_time", DEFAULT_CHECKIN_TIME)
        ob_checkout_time = ob.get("checkout_time", DEFAULT_CHECKOUT_TIME)
        curr = s_date
        seg_start = None
        while curr < e_date:
            d_str = curr.strftime("%Y-%m-%d")
            if d_str not in occupied:
                occupied.add(d_str)
                if seg_start is None:
                    seg_start = curr
            else:
                if seg_start is not None:
                    combined.append({
                        "start": seg_start.strftime("%Y-%m-%d"),
                        "end": curr.strftime("%Y-%m-%d"),
                        "label": ob_label,
                        "type": ob_type,
                        "code": ob_code,
                        "url": ob_url,
                        "res_key": ob_res_key,
                        "modified": ob_modified,
                        "orig_start": ob_orig_start,
                        "orig_end": ob_orig_end,
                        "checkin_time": ob_checkin_time,
                        "checkout_time": ob_checkout_time,
                    })
                    seg_start = None
            curr += timedelta(days=1)
        if seg_start is not None:
            combined.append({
                "start": seg_start.strftime("%Y-%m-%d"),
                "end": e_date.strftime("%Y-%m-%d"),
                "label": ob_label,
                "type": ob_type,
                "code": ob_code,
                "url": ob_url,
                "res_key": ob_res_key,
                "modified": ob_modified,
                "orig_start": ob_orig_start,
                "orig_end": ob_orig_end,
                "checkin_time": ob_checkin_time,
                "checkout_time": ob_checkout_time,
            })
    combined.sort(key=lambda x: (x["start"], x["end"]))
    return combined


def _expand_blocks_to_dates(blocks: List[Dict[str, Any]]) -> Set[str]:
    dates: Set[str] = set()
    for b in blocks:
        try:
            curr = datetime.strptime(b["start"], "%Y-%m-%d").date()
            end_dt = datetime.strptime(b["end"], "%Y-%m-%d").date()
            while curr < end_dt:
                dates.add(curr.strftime("%Y-%m-%d"))
                curr += timedelta(days=1)
        except ValueError:
            continue
    return dates


def _normalize_hhmm(val: Any, default: str) -> str:
    s = str(val or "").strip()
    if re.match(r"^\d{2}:\d{2}$", s):
        hh, mm = int(s[:2]), int(s[3:])
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return s
    return default


def save_ical_links(airbnb_url: str, vrbo_url: str, filepath: str = ICAL_LINKS_FILE) -> None:
    payload = {
        "airbnb": (airbnb_url or "").strip(),
        "vrbo": (vrbo_url or "").strip(),
    }
    try:
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.write("\n")
        logger.info(f"Saved private iCal links metadata to {filepath}.")
    except Exception as e:
        logger.warning(f"Failed to write {filepath}: {e}")


def load_reservation_overrides(filepath: str = RESERVATION_OVERRIDES_FILE) -> Dict[str, Any]:
    if not os.path.exists(filepath):
        return {}
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            logger.info(f"Loaded {len(data)} reservation override(s) from {filepath}.")
            return data
    except Exception as e:
        logger.warning(f"Failed to read {filepath}: {e}")
    return {}


def save_reservations_snapshot(
    manual_blocks: List[Dict[str, Any]],
    airbnb_blocks: List[Dict[str, Any]],
    vrbo_blocks: List[Dict[str, Any]],
    airbnb_fetch_ok: bool,
    vrbo_fetch_ok: bool,
    echo_pairs: Set[Tuple[str, str]],
    filepath: str = RESERVATIONS_SNAPSHOT_FILE
) -> None:
    prev_by_cat: Dict[str, List[Dict[str, Any]]] = {"airbnb": [], "vrbo": []}
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                prev_data = json.load(f)
            if isinstance(prev_data, list):
                for item in prev_data:
                    cat = item.get("category")
                    if cat in prev_by_cat:
                        prev_by_cat[cat].append(item)
        except Exception:
            pass

    snapshot: List[Dict[str, Any]] = []

    for b in manual_blocks:
        raw_type = (b.get("type") or "").strip().lower()
        raw_label = (b.get("label") or "").strip().lower()
        is_owner = raw_type in ("owner", "owner stay") or "owner" in raw_label
        snapshot.append({
            "res_key": b["res_key"],
            "id": b.get("id", ""),
            "start": b["start"],
            "end": b["end"],
            "category": "owner" if is_owner else "direct",
            "typeLabel": "Owner" if is_owner else "Direct",
            "label": "Owner Stay" if is_owner else "Direct Booking",
            "code": "",
            "url": "",
        })

    covered_echo_dates = _expand_blocks_to_dates(manual_blocks).union(_expand_blocks_to_dates(vrbo_blocks))
    for s_pair, e_pair in echo_pairs:
        covered_echo_dates.update(_expand_blocks_to_dates([{"start": s_pair, "end": e_pair}]))

    if airbnb_fetch_ok:
        for b in airbnb_blocks:
            if b.get("is_not_available"):
                if (b["start"], b["end"]) in echo_pairs or _expand_blocks_to_dates([b]).issubset(covered_echo_dates):
                    continue
            snapshot.append({
                "res_key": b["res_key"],
                "id": "",
                "start": b["start"],
                "end": b["end"],
                "category": "airbnb",
                "typeLabel": "Airbnb",
                "label": "Airbnb Reservation",
                "code": b.get("code", ""),
                "url": b.get("url", ""),
            })
    else:
        snapshot.extend(prev_by_cat["airbnb"])

    if vrbo_fetch_ok:
        for b in vrbo_blocks:
            snapshot.append({
                "res_key": b["res_key"],
                "id": "",
                "start": b["start"],
                "end": b["end"],
                "category": "vrbo",
                "typeLabel": "Vrbo",
                "label": "Vrbo Reservation",
                "code": b.get("code", ""),
                "url": b.get("url", ""),
            })
    else:
        snapshot.extend(prev_by_cat["vrbo"])

    snapshot.sort(key=lambda x: (x["start"], x["end"], x["res_key"]))
    try:
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, indent=2)
            f.write("\n")
        logger.info(f"Saved {len(snapshot)} reservations to {filepath}.")
    except Exception as e:
        logger.warning(f"Failed to write {filepath}: {e}")


def cleanup_and_apply_overrides(
    manual_blocks: List[Dict[str, Any]],
    airbnb_blocks: List[Dict[str, Any]],
    vrbo_blocks: List[Dict[str, Any]],
    overrides: Dict[str, Any],
    airbnb_fetch_ok: bool,
    vrbo_fetch_ok: bool,
    overrides_filepath: str = RESERVATION_OVERRIDES_FILE
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], Set[Tuple[str, str]]]:
    today_local = datetime.now(ZoneInfo(TIMEZONE_STR)).date() if ZoneInfo else (datetime.utcnow() - timedelta(hours=7)).date()
    today_str = today_local.strftime("%Y-%m-%d")
    expire_cutoff = (today_local - timedelta(days=60)).strftime("%Y-%m-%d")

    eff_manual = [dict(b) for b in manual_blocks]
    eff_airbnb = [dict(b) for b in airbnb_blocks]
    eff_vrbo = [dict(b) for b in vrbo_blocks]

    live_manual_keys = {b["res_key"] for b in eff_manual}
    live_airbnb_keys = {b["res_key"] for b in eff_airbnb}
    live_vrbo_keys = {b["res_key"] for b in eff_vrbo}

    cleaned_overrides: Dict[str, Any] = {}
    removed_keys: List[str] = []

    for res_key, ov in overrides.items():
        if not isinstance(ov, dict):
            removed_keys.append(res_key)
            continue
        new_s = str(ov.get("new_start", "")).strip()
        new_e = str(ov.get("new_end", "")).strip()
        orig_s = str(ov.get("orig_start", "")).strip()
        orig_e = str(ov.get("orig_end", "")).strip()
        try:
            ns_dt = datetime.strptime(new_s, "%Y-%m-%d").date()
            ne_dt = datetime.strptime(new_e, "%Y-%m-%d").date()
            if ne_dt <= ns_dt:
                removed_keys.append(res_key)
                continue
        except ValueError:
            removed_keys.append(res_key)
            continue

        max_end = max(orig_e, new_e) if orig_e else new_e
        if max_end < expire_cutoff:
            removed_keys.append(res_key)
            continue

        if res_key.startswith("manual:"):
            if res_key not in live_manual_keys:
                logger.info(f"Auto-removing override for deleted/cancelled manual booking: {res_key}")
                removed_keys.append(res_key)
                continue
        elif res_key.startswith("airbnb:"):
            if airbnb_fetch_ok and res_key not in live_airbnb_keys:
                # If original checkout hasn't passed yet, disappearing from live iCal means cancelled.
                if orig_e and today_str < orig_e:
                    logger.info(f"Auto-removing override for cancelled Airbnb booking: {res_key}")
                    removed_keys.append(res_key)
                    continue
        elif res_key.startswith("vrbo:"):
            if vrbo_fetch_ok and res_key not in live_vrbo_keys:
                if orig_e and today_str < orig_e:
                    logger.info(f"Auto-removing override for cancelled Vrbo booking: {res_key}")
                    removed_keys.append(res_key)
                    continue

        cleaned_overrides[res_key] = ov

    if removed_keys and os.path.exists(overrides_filepath):
        try:
            with open(overrides_filepath, "w", encoding="utf-8") as f:
                json.dump(cleaned_overrides, f, indent=2)
                f.write("\n")
            logger.info(f"Cleaned {len(removed_keys)} cancelled/expired override(s) from {overrides_filepath}.")
        except Exception as e:
            logger.warning(f"Failed to save cleaned {overrides_filepath}: {e}")

    ota_extension_ics_blocks: List[Dict[str, str]] = []
    echo_pairs: Set[Tuple[str, str]] = set()
    for b in manual_blocks:
        echo_pairs.add((b["start"], b["end"]))
    for b in vrbo_blocks:
        echo_pairs.add((b["start"], b["end"]))

    def _collect_ota_extensions(orig_s: str, orig_e: str, new_s: str, new_e: str) -> None:
        if orig_s and new_s < orig_s:
            ext_end = orig_s if orig_s < new_e else new_e
            if ext_end > new_s:
                ota_extension_ics_blocks.append({"start": new_s, "end": ext_end, "label": "Reserved", "type": "Extension"})
                echo_pairs.add((new_s, ext_end))
        if orig_e and new_e > orig_e:
            ext_start = orig_e if orig_e > new_s else new_s
            if new_e > ext_start:
                ota_extension_ics_blocks.append({"start": ext_start, "end": new_e, "label": "Reserved", "type": "Extension"})
                echo_pairs.add((ext_start, new_e))

    for b in eff_manual:
        ov = cleaned_overrides.get(b["res_key"])
        if ov:
            b["orig_start"] = b["start"]
            b["orig_end"] = b["end"]
            b["start"] = ov["new_start"]
            b["end"] = ov["new_end"]
            b["checkin_time"] = _normalize_hhmm(ov.get("checkin_time"), DEFAULT_CHECKIN_TIME)
            b["checkout_time"] = _normalize_hhmm(ov.get("checkout_time"), DEFAULT_CHECKOUT_TIME)
            b["modified"] = True
            echo_pairs.add((b["start"], b["end"]))

    applied_airbnb_keys: Set[str] = set()
    for b in eff_airbnb:
        ov = cleaned_overrides.get(b["res_key"])
        if ov:
            orig_s, orig_e = b["start"], b["end"]
            b["orig_start"] = orig_s
            b["orig_end"] = orig_e
            b["start"] = ov["new_start"]
            b["end"] = ov["new_end"]
            b["checkin_time"] = _normalize_hhmm(ov.get("checkin_time"), DEFAULT_CHECKIN_TIME)
            b["checkout_time"] = _normalize_hhmm(ov.get("checkout_time"), DEFAULT_CHECKOUT_TIME)
            b["modified"] = True
            applied_airbnb_keys.add(b["res_key"])
            _collect_ota_extensions(orig_s, orig_e, b["start"], b["end"])

    applied_vrbo_keys: Set[str] = set()
    for b in eff_vrbo:
        ov = cleaned_overrides.get(b["res_key"])
        if ov:
            orig_s, orig_e = b["start"], b["end"]
            b["orig_start"] = orig_s
            b["orig_end"] = orig_e
            b["start"] = ov["new_start"]
            b["end"] = ov["new_end"]
            b["checkin_time"] = _normalize_hhmm(ov.get("checkin_time"), DEFAULT_CHECKIN_TIME)
            b["checkout_time"] = _normalize_hhmm(ov.get("checkout_time"), DEFAULT_CHECKOUT_TIME)
            b["modified"] = True
            applied_vrbo_keys.add(b["res_key"])
            _collect_ota_extensions(orig_s, orig_e, b["start"], b["end"])

    # If an extended OTA stay passed its original checkout date and dropped off the OTA's iCal
    # while the extended stay is still active (new_end >= today), retain it so Cleaning/Bookings/ICS stay accurate.
    for res_key, ov in cleaned_overrides.items():
        if res_key.startswith("airbnb:") and res_key not in applied_airbnb_keys:
            if ov.get("new_end", "") >= today_str:
                code = res_key.split(":", 1)[1] if "_" not in res_key.split(":", 1)[1] else ""
                url = f"https://www.airbnb.com/hosting/reservations/details/{code}" if code else ""
                eff_airbnb.append({
                    "res_key": res_key,
                    "start": ov["new_start"],
                    "end": ov["new_end"],
                    "orig_start": ov.get("orig_start", ov["new_start"]),
                    "orig_end": ov.get("orig_end", ov["new_end"]),
                    "checkin_time": _normalize_hhmm(ov.get("checkin_time"), DEFAULT_CHECKIN_TIME),
                    "checkout_time": _normalize_hhmm(ov.get("checkout_time"), DEFAULT_CHECKOUT_TIME),
                    "label": "Airbnb Reservation",
                    "type": "Airbnb",
                    "code": code,
                    "url": url,
                    "modified": True,
                    "is_not_available": False,
                })
                _collect_ota_extensions(ov.get("orig_start", ""), ov.get("orig_end", ""), ov["new_start"], ov["new_end"])
        elif res_key.startswith("vrbo:") and res_key not in applied_vrbo_keys:
            if ov.get("new_end", "") >= today_str:
                eff_vrbo.append({
                    "res_key": res_key,
                    "start": ov["new_start"],
                    "end": ov["new_end"],
                    "orig_start": ov.get("orig_start", ov["new_start"]),
                    "orig_end": ov.get("orig_end", ov["new_end"]),
                    "checkin_time": _normalize_hhmm(ov.get("checkin_time"), DEFAULT_CHECKIN_TIME),
                    "checkout_time": _normalize_hhmm(ov.get("checkout_time"), DEFAULT_CHECKOUT_TIME),
                    "label": "Vrbo Reservation",
                    "type": "Vrbo",
                    "code": "",
                    "url": "",
                    "modified": True,
                    "is_not_available": False,
                })
                _collect_ota_extensions(ov.get("orig_start", ""), ov.get("orig_end", ""), ov["new_start"], ov["new_end"])

    # Drop echoed uncoded "Airbnb (Not available)" blocks that mirror direct/Vrbo/extension blocks
    eff_airbnb = [
        b for b in eff_airbnb
        if not (b.get("is_not_available") and (b["start"], b["end"]) in echo_pairs)
    ]

    eff_manual.sort(key=lambda x: (x["start"], x["end"]))
    eff_airbnb.sort(key=lambda x: (x["start"], x["end"]))
    eff_vrbo.sort(key=lambda x: (x["start"], x["end"]))

    return eff_manual, eff_airbnb, eff_vrbo, ota_extension_ics_blocks, echo_pairs


# ---------------------------------------------------------------------------
# 0B. Direct Airbnb iCalendar (.ics) Availability & Turnover Extractor
# ---------------------------------------------------------------------------
class AirbnbICalExtractor:
    def __init__(self, ical_url: str):
        self.ical_url = ical_url
        self.last_fetch_ok = False

    def fetch_ical_data(self) -> Tuple[Set[str], List[Dict[str, Any]]]:
        blocked_dates: Set[str] = set()
        event_blocks: List[Dict[str, Any]] = []
        self.last_fetch_ok = False
        if not self.ical_url:
            return blocked_dates, event_blocks

        headers = {"User-Agent": "Mozilla/5.0 (compatible; MammothCharmCalendarSync/4.4.1; +https://mammothcharm.com)"}
        try:
            logger.info("Fetching live availability directly from Airbnb iCal feed...")
            response = requests.get(self.ical_url, headers=headers, timeout=20)
            if response.status_code != 200:
                logger.warning(f"Airbnb iCal returned HTTP {response.status_code}. Falling back to PriceLabs availability.")
                return blocked_dates, event_blocks

            self.last_fetch_ok = True
            today_local = datetime.now(ZoneInfo(TIMEZONE_STR)).date() if ZoneInfo else (datetime.utcnow() - timedelta(hours=7)).date()
            raw_ics = response.text.replace("\r\n ", "").replace("\r\n\t", "").replace("\n ", "")
            events = re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", raw_ics, re.DOTALL)
            for event_block in events:
                dtstart_match = re.search(r"DTSTART(?:;[^:]*)?:(\d{8})", event_block)
                dtend_match = re.search(r"DTEND(?:;[^:]*)?:(\d{8})", event_block)
                summary_match = re.search(r"SUMMARY(?:;[^:]*)?:([^\r\n]+)", event_block)
                summary_text = summary_match.group(1).strip() if summary_match else ""
                if dtstart_match and dtend_match:
                    try:
                        start_date = datetime.strptime(dtstart_match.group(1), "%Y%m%d").date()
                        end_date = datetime.strptime(dtend_match.group(1), "%Y%m%d").date()
                        if end_date <= start_date:
                            continue
                        is_not_available = "not available" in summary_text.lower()
                        nights = (end_date - start_date).days
                        # Skip Airbnb's automatic same-day advance-notice block (today)
                        # and 1-year rolling booking-horizon boundary block so they never
                        # appear as fake turnovers or ghost STR bookings.
                        if is_not_available and nights <= 2:
                            if start_date <= today_local and end_date <= today_local + timedelta(days=1):
                                continue
                            if start_date >= today_local + timedelta(days=363):
                                continue
                        res_match = re.search(r"https://www\.airbnb\.com/hosting/reservations/details/([A-Z0-9]+)", event_block)
                        res_code = res_match.group(1) if res_match else ""
                        res_url = f"https://www.airbnb.com/hosting/reservations/details/{res_code}" if res_code else ""
                        s_str = start_date.strftime("%Y-%m-%d")
                        e_str = end_date.strftime("%Y-%m-%d")
                        res_key = f"airbnb:{res_code}" if res_code else f"airbnb:{s_str}_{e_str}"
                        event_blocks.append({
                            "res_key": res_key,
                            "start": s_str,
                            "end": e_str,
                            "orig_start": s_str,
                            "orig_end": e_str,
                            "checkin_time": DEFAULT_CHECKIN_TIME,
                            "checkout_time": DEFAULT_CHECKOUT_TIME,
                            "label": "Airbnb Reservation",
                            "type": "Airbnb",
                            "code": res_code,
                            "url": res_url,
                            "modified": False,
                            "is_not_available": is_not_available and not bool(res_code),
                        })
                        curr = start_date
                        while curr < end_date:
                            blocked_dates.add(curr.strftime("%Y-%m-%d"))
                            curr += timedelta(days=1)
                    except ValueError:
                        continue
            event_blocks.sort(key=lambda x: (x["start"], x["end"]))
            logger.info(f"Successfully parsed {len(blocked_dates)} booked nights across {len(event_blocks)} reservation blocks from Airbnb iCal.")
        except Exception as e:
            logger.warning(f"Failed to fetch Airbnb iCal ({e}). Falling back to PriceLabs availability.")
        return blocked_dates, event_blocks


# ---------------------------------------------------------------------------
# 0C. Direct Vrbo iCalendar (.ics) Availability & Turnover Extractor
# ---------------------------------------------------------------------------
class VrboICalExtractor:
    def __init__(self, ical_url: str):
        self.ical_url = ical_url
        self.last_fetch_ok = False

    def fetch_ical_data(self) -> Tuple[Set[str], List[Dict[str, Any]]]:
        blocked_dates: Set[str] = set()
        event_blocks: List[Dict[str, Any]] = []
        self.last_fetch_ok = False
        if not self.ical_url:
            return blocked_dates, event_blocks

        headers = {"User-Agent": "Mozilla/5.0 (compatible; MammothCharmCalendarSync/4.4.1; +https://mammothcharm.com)"}
        try:
            logger.info("Fetching live availability directly from Vrbo iCal feed...")
            response = requests.get(self.ical_url, headers=headers, timeout=20)
            if response.status_code != 200:
                logger.warning(f"Vrbo iCal returned HTTP {response.status_code}. Continuing without Vrbo feed.")
                return blocked_dates, event_blocks

            self.last_fetch_ok = True
            raw_ics = response.text.replace("\r\n ", "").replace("\r\n\t", "").replace("\n ", "")
            events = re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", raw_ics, re.DOTALL)
            for event_block in events:
                dtstart_match = re.search(r"DTSTART(?:;[^:]*)?:(\d{8})", event_block)
                dtend_match = re.search(r"DTEND(?:;[^:]*)?:(\d{8})", event_block)
                summary_match = re.search(r"SUMMARY(?:;[^:]*)?:([^\r\n]+)", event_block)
                summary_text = summary_match.group(1).strip() if summary_match else ""
                if dtstart_match and dtend_match:
                    try:
                        start_date = datetime.strptime(dtstart_match.group(1), "%Y%m%d").date()
                        end_date = datetime.strptime(dtend_match.group(1), "%Y%m%d").date()
                        if end_date <= start_date:
                            continue
                        # Skip Vrbo's automatic calendar-window "Blocked" events (past/future horizon)
                        if "blocked" in summary_text.lower():
                            continue
                        label = "Vrbo Reservation"
                        if " - " in summary_text:
                            guest_part = summary_text.split(" - ", 1)[1].strip()
                            if guest_part:
                                label = guest_part
                        s_str = start_date.strftime("%Y-%m-%d")
                        e_str = end_date.strftime("%Y-%m-%d")
                        event_blocks.append({
                            "res_key": f"vrbo:{s_str}_{e_str}",
                            "start": s_str,
                            "end": e_str,
                            "orig_start": s_str,
                            "orig_end": e_str,
                            "checkin_time": DEFAULT_CHECKIN_TIME,
                            "checkout_time": DEFAULT_CHECKOUT_TIME,
                            "label": label,
                            "type": "Vrbo",
                            "code": "",
                            "url": "",
                            "modified": False,
                            "is_not_available": False,
                        })
                        curr = start_date
                        while curr < end_date:
                            blocked_dates.add(curr.strftime("%Y-%m-%d"))
                            curr += timedelta(days=1)
                    except ValueError:
                        continue
            event_blocks.sort(key=lambda x: (x["start"], x["end"]))
            logger.info(f"Successfully parsed {len(blocked_dates)} booked nights across {len(event_blocks)} reservation blocks from Vrbo iCal.")
        except Exception as e:
            logger.warning(f"Failed to fetch Vrbo iCal ({e}). Continuing without Vrbo feed.")
        return blocked_dates, event_blocks


# ---------------------------------------------------------------------------
# 1. PriceLabs Data Extractor
# ---------------------------------------------------------------------------
class PriceLabsExtractor:
    API_BASE_URL = "https://api.pricelabs.co/v1"

    def __init__(self, api_key: str, listing_id: str, pms: str = "airbnb", external_blocked: Set[str] = None, discount_pct: float = DEFAULT_DIRECT_DISCOUNT_PCT):
        self.api_key = api_key
        self.listing_id = listing_id
        self.pms = pms
        self.external_blocked = external_blocked or set()
        self.discount_pct = discount_pct
        self.discount_multiplier = 1.0 - (discount_pct / 100.0)

    def fetch_pricing(self) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Set[str]]:
        if not self.api_key:
            raise ValueError("Missing PriceLabs credentials.")
        headers = {"X-API-Key": self.api_key, "Content-Type": "application/json", "Accept": "application/json"}
        url = f"{self.API_BASE_URL}/listing_prices"
        payload = {"listings": [{"id": self.listing_id, "pms": self.pms}]}

        logger.info(f"Querying PriceLabs API for listing {self.listing_id} ({self.pms})...")
        response = requests.post(url, headers=headers, json=payload, timeout=30)
        if response.status_code == 200:
            data = response.json()
            pricing_data = []
            if isinstance(data, list) and len(data) > 0:
                pricing_data = data[0].get("data", [])
            elif isinstance(data, dict):
                listings_array = data.get("listings", data.get("prices", []))
                pricing_data = listings_array[0].get("data", []) if (listings_array and isinstance(listings_array, list)) else data.get("data", [])
            logger.info(f"Successfully retrieved {len(pricing_data)} daily price records.")
            return self._normalize_records(pricing_data)
        raise RuntimeError(f"PriceLabs API request failed: {response.status_code}")

    def _determine_availability(self, r: Dict[str, Any], d_str: str) -> bool:
          # Master check: Only block dates present in Airbnb live iCal or direct_bookings.json
          if d_str in self.external_blocked:
            return False
          return True

    def _apply_orphan_gap_rules(self, records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not records:
            return records
        records.sort(key=lambda x: x["date"])
        n = len(records)
        i = 0
        leading_remove_indices: Set[int] = set()
        while i < n:
            if not records[i]["available"]:
                i += 1
                continue
            j = i
            while j < n and records[j]["available"]:
                j += 1
            can_any_book = False
            for k in range(i, j):
                remaining_open_nights = j - k
                max_req_min = 1
                possible_from_k = False
                for m_idx in range(k, j):
                    try:
                        day_min = int(records[m_idx].get("min_stay", 2))
                    except (ValueError, TypeError):
                        day_min = 2
                    if day_min > max_req_min:
                        max_req_min = day_min
                    nights_so_far = (m_idx - k) + 1
                    if nights_so_far >= max_req_min and nights_so_far <= remaining_open_nights:
                        possible_from_k = True
                        break
                if possible_from_k:
                    can_any_book = True
                    break
            if not can_any_book:
                if i == 0:
                    for k in range(i, j):
                        leading_remove_indices.add(k)
                else:
                    for k in range(i, j):
                        records[k]["available"] = False
            i = j
        if leading_remove_indices:
            records = [rec for idx, rec in enumerate(records) if idx not in leading_remove_indices]
        return records

    def _normalize_records(self, raw_records: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Set[str]]:
        today = datetime.now(ZoneInfo(TIMEZONE_STR)).date() if ZoneInfo else (datetime.utcnow() - timedelta(hours=7)).date()
        start_date = today + timedelta(days=1)
        end_date = start_date + timedelta(days=365)

        holiday_catalog = {}
        for y in range(today.year, today.year + 3):
            holiday_catalog.update(calculate_us_holidays(y))

        standard_records = []
        discounted_records = []
        raw_booked_dates: Set[str] = set(self.external_blocked)

        for r in raw_records:
            d_str = r.get("date")
            if not d_str:
                continue
            try:
                d_obj = datetime.strptime(d_str, "%Y-%m-%d").date()
            except ValueError:
                continue
            is_avail = self._determine_availability(r, d_str)
            if not is_avail:
                raw_booked_dates.add(d_str)
            if d_obj < start_date or d_obj > end_date:
                continue

            holiday_name = holiday_catalog.get(d_str, "")
            raw_price = r.get("price") or r.get("final_price") or r.get("recommended_price") or 0
            try:
                base_price = float(raw_price)
                std_price = round(base_price)
                disc_price = round(base_price * self.discount_multiplier)
            except (ValueError, TypeError):
                std_price, disc_price = 0, 0

            min_stay = str(r.get("min_stay", "2"))
            standard_records.append({"date": d_str, "price": str(std_price), "min_stay": min_stay, "available": is_avail, "holiday": holiday_name})
            discounted_records.append({"date": d_str, "price": str(disc_price), "min_stay": min_stay, "available": is_avail, "holiday": holiday_name})

        return self._apply_orphan_gap_rules(standard_records), self._apply_orphan_gap_rules(discounted_records), raw_booked_dates


# ---------------------------------------------------------------------------
# 2. RFC 5545 iCalendar (.ics) Builder
# ---------------------------------------------------------------------------
class ICSCalendarBuilder:
    def __init__(self, calendar_name: str, timezone: str = TIMEZONE_STR):
        self.calendar_name = calendar_name
        self.timezone = timezone

    def build_ics(self, pricing_records: List[Dict[str, Any]], uid_prefix: str = "pricelabs") -> str:
        now_utc = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
        lines = [
            "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Mammoth Charm LLC//PriceLabs Calendar Sync//EN",
            "CALSCALE:GREGORIAN", "METHOD:PUBLISH", f"X-WR-CALNAME:{self.calendar_name}", f"X-WR-TIMEZONE:{self.timezone}"
        ]
        for item in pricing_records:
            d_str = item.get("date")
            if not d_str:
                continue
            d_obj = datetime.strptime(d_str, "%Y-%m-%d").date()
            dtstart = d_obj.strftime("%Y%m%d")
            dtend = (d_obj + timedelta(days=1)).strftime("%Y%m%d")
            holiday = item.get("holiday", "")
            holiday_suffix = f" [{holiday}]" if holiday else ""
            if not item.get("available", True):
                event_title = f"Unavailable{holiday_suffix}"
            else:
                event_title = f"${item.get('price', '0')} | {item.get('min_stay', '2')} Night Min{holiday_suffix}"
            lines.extend([
                "BEGIN:VEVENT", f"UID:{uid_prefix}-{dtstart}@mammothcharm.com", f"DTSTAMP:{now_utc}",
                f"DTSTART;VALUE=DATE:{dtstart}", f"DTEND;VALUE=DATE:{dtend}", f"SUMMARY:{event_title}",
                "STATUS:CONFIRMED", "TRANSP:TRANSPARENT", "END:VEVENT"
            ])
        lines.append("END:VCALENDAR")
        return "\r\n".join(lines) + "\r\n"


# ---------------------------------------------------------------------------
# 3. Interactive Guest HTML Calendar Grid Builder
# ---------------------------------------------------------------------------
class HTMLCalendarBuilder:
    def __init__(self, title: str):
        self.title = title

    def build_html(self, pricing_records: List[Dict[str, Any]]) -> str:
        records_json = json.dumps(pricing_records)
        now_local = datetime.now(ZoneInfo(TIMEZONE_STR)) if ZoneInfo else datetime.utcnow() - timedelta(hours=7)
        updated_str = f"{now_local.strftime('%b %d, %Y')} at {now_local.strftime('%I:%M %p').lstrip('0').lower()}"

        holiday_map = {}
        for y in range(now_local.year, now_local.year + 3):
            holiday_map.update(calculate_us_holidays(y))
        holidays_json = json.dumps(holiday_map)

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{self.title}</title>
<style>
  :root {{
    --bg-avail: #dcfce7; --border-avail: #86efac; --text-avail: #166534;
    --bg-unavail: #e2e8f0; --border-unavail: #94a3b8; --bg-past: #f8fafc;
    --header-bg: #00c4b3; --header-text: #0f172a; --star-color: #0f172a;
  }}
  * {{ box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
  body {{ margin: 0; padding: 0; background: transparent; color: #1e293b; overflow-x: hidden; width: 100%; }}
  .cal-container {{ width: 100%; max-width: 900px; margin: 0 auto; border: 1px solid #cbd5e1; border-radius: 6px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.05); background: #ffffff; }}
  .cal-header {{ display: flex; justify-content: space-between; align-items: center; padding: 14px 18px; background: #0f172a; color: #ffffff; }}
  .cal-title {{ font-size: 1.35rem; font-weight: 800; margin: 0; color: #ffffff; letter-spacing: -0.01em; }}
  .nav-btns {{ display: flex; gap: 8px; align-items: center; }}
  .nav-btn {{ background: #00c4b3; border: none; color: #0f172a; padding: 8px 14px; border-radius: 6px; cursor: pointer; font-weight: 700; font-size: 0.88rem; transition: background 0.15s; white-space: nowrap; }}
  .nav-btn:hover {{ background: #00a89a; }}
  .legend {{ display: flex; gap: 12px; padding: 10px 18px; background: #f8fafc; border-bottom: 1px solid #e2e8f0; align-items: center; justify-content: space-between; flex-wrap: wrap; }}
  .legend-items {{ display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }}
  .legend-pill {{ display: inline-flex; align-items: center; padding: 4px 10px; border-radius: 4px; font-size: 0.8rem; font-weight: 700; }}
  .pill-avail {{ background: var(--bg-avail); color: var(--text-avail); border: 1px solid var(--border-avail); }}
  .pill-unavail {{ background: var(--bg-unavail); color: #334155; border: 1px solid var(--border-unavail); }}
  .pill-holiday {{ background: transparent; color: var(--star-color); font-weight: 800; font-size: 0.85rem; padding: 0; }}
  .updated-label {{ color: #64748b; font-size: 0.75rem; font-weight: 500; }}
  .quote-prompt {{ background: #f0fdfa; border-bottom: 1px solid #ccfbf1; padding: 6px 18px; font-size: 0.8rem; font-weight: 600; color: #0f766e; display: flex; justify-content: space-between; align-items: center; min-height: 36px; }}
  .clear-btn {{ background: #ffffff; border: 1px solid #0f766e; color: #0f766e; border-radius: 4px; padding: 3px 10px; font-size: 0.74rem; font-weight: 700; cursor: pointer; display: none; margin-left: auto; transition: all 0.15s; }}
  .clear-btn:hover {{ background: #0f766e; color: #ffffff; }}
  .weekdays {{ display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); background: #f1f5f9; border-bottom: 1px solid #e2e8f0; text-align: center; font-weight: 700; font-size: 0.8rem; padding: 8px 0; color: #334155; }}
  .days-grid {{ display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 1px; background: #cbd5e1; }}
  .day-cell {{ min-height: 75px; background: #fff; padding: 6px; display: flex; flex-direction: column; justify-content: space-between; transition: background 0.12s; user-select: none; min-width: 0; overflow: hidden; }}
  .day-cell.empty {{ background: var(--bg-past); }}
  .day-cell.avail {{ background: var(--bg-avail); cursor: pointer; }}
  .day-cell.avail:hover {{ filter: brightness(0.96); }}
  .day-cell.unavail {{ background: var(--bg-unavail); }}
  .day-cell.unavail.turnaround-checkin-booked {{ background: linear-gradient(135deg, var(--bg-avail) 50%, var(--bg-unavail) 50%); }}
  .day-cell.unavail.turnaround-past-booked {{ background: linear-gradient(135deg, var(--bg-past) 50%, var(--bg-unavail) 50%); }}
  .day-cell.avail.turnaround-checkout-avail {{ background: linear-gradient(135deg, var(--bg-unavail) 50%, var(--bg-avail) 50%); }}
  .day-cell.unavail.checkout-eligible {{ cursor: pointer; outline: 2.5px dashed #0d9488; outline-offset: -2.5px; }}
  .day-cell.unavail.checkout-eligible:hover {{ filter: brightness(0.95); }}
  .day-cell.selected-endpoint {{ background: var(--header-bg) !important; color: var(--header-text) !important; outline: none !important; }}
  .day-cell.selected-endpoint .price, .day-cell.selected-endpoint .min-stay, .day-cell.selected-endpoint .day-num {{ color: var(--header-text) !important; }}
  .day-cell.in-range {{ background: #ccfbf1 !important; }}
  .endpoint-badge {{ font-size: 0.62rem; font-weight: 800; text-transform: uppercase; background: #0f172a; color: #fff; padding: 2px 5px; border-radius: 3px; display: inline-block; margin-top: 2px; white-space: nowrap; letter-spacing: 0.02em; }}
  .day-top {{ display: flex; justify-content: space-between; align-items: flex-start; width: 100%; height: 16px; }}
  .holiday-star {{ font-size: 1rem; color: var(--star-color); line-height: 1; text-shadow: 0 1px 1px rgba(0,0,0,0.1); }}
  .day-num {{ font-size: 0.85rem; font-weight: 700; text-align: right; color: #475569; margin-left: auto; line-height: 1; }}
  .day-content {{ text-align: center; margin: auto 0; width: 100%; }}
  .price {{ font-size: 1.05rem; font-weight: 800; color: var(--text-avail); display: block; line-height: 1.15; white-space: nowrap; }}
  .min-stay {{ font-size: 0.72rem; color: #334155; display: block; margin-top: 2px; font-weight: 600; line-height: 1.1; white-space: nowrap; }}
  .quote-card {{ background: #f8fafc; border-top: 2px solid var(--header-bg); padding: 14px 18px; display: none; }}
  .quote-grid {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; }}
  .quote-details {{ font-size: 0.88rem; color: #334155; line-height: 1.5; }}
  .quote-right {{ text-align: right; display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }}
  .quote-total {{ font-size: 1.3rem; font-weight: 800; color: #0f172a; }}
  .quote-btn {{ background: var(--header-bg); color: var(--header-text); border: none; font-weight: 800; font-size: 0.88rem; padding: 10px 16px; border-radius: 6px; cursor: pointer; transition: background 0.15s; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }}
  .quote-btn:hover {{ background: #00a89a; }}
  .quote-error {{ color: #be123c; font-size: 0.85rem; font-weight: 700; }}
  .inquiry-form {{ margin-top: 14px; padding-top: 14px; border-top: 1px solid #cbd5e1; display: none; }}
  .form-row {{ display: grid; grid-template-columns: 1.2fr 1.3fr 1fr 0.9fr; gap: 10px; margin-bottom: 10px; }}
  .form-input {{ width: 100%; padding: 8px 10px; border: 1px solid #cbd5e1; border-radius: 5px; font-size: 0.85rem; }}
  .form-submit-row {{ display: flex; gap: 10px; align-items: center; }}
  .submit-btn {{ background: #0f172a; color: #ffffff; border: none; font-weight: 700; font-size: 0.85rem; padding: 9px 18px; border-radius: 5px; cursor: pointer; white-space: nowrap; }}
  .submit-btn:hover {{ background: #1e293b; }}
  .form-status {{ font-size: 0.85rem; font-weight: 700; margin-top: 8px; display: none; }}
  .monthly-holidays {{ background: #f8fafc; padding: 12px 18px; font-size: 0.85rem; color: #334155; border-top: 1px solid #cbd5e1; }}
  .holiday-list-title {{ font-weight: 800; margin-bottom: 6px; color: #0f172a; text-transform: uppercase; font-size: 0.75rem; letter-spacing: 0.05em; }}
  .holiday-list {{ margin: 0; padding: 0; list-style: none; display: flex; flex-wrap: wrap; gap: 12px 24px; }}
  .holiday-item {{ display: flex; align-items: center; gap: 6px; font-weight: 500; }}
  @media (max-width: 650px) {{
    .cal-header {{ flex-direction: row; justify-content: space-between; align-items: center; padding: 10px 12px; gap: 6px; }}
    .cal-title {{ font-size: 1.05rem; }}
    .nav-btns {{ gap: 4px; }}
    .nav-btn {{ padding: 6px 9px; font-size: 0.74rem; border-radius: 5px; }}
    .legend {{ padding: 8px 10px; gap: 6px; }}
    .legend-items {{ gap: 6px; }}
    .legend-pill {{ padding: 3px 7px; font-size: 0.68rem; }}
    .pill-holiday {{ font-size: 0.72rem; }}
    .updated-label {{ font-size: 0.66rem; width: 100%; }}
    .quote-prompt {{ padding: 5px 10px; font-size: 0.68rem; min-height: 30px; }}
    .clear-btn {{ padding: 2px 8px; font-size: 0.68rem; }}
    .weekdays {{ font-size: 0.68rem; padding: 5px 0; }}
    .day-cell {{ min-height: 52px; padding: 3px 2px; }}
    .day-top {{ height: 12px; }}
    .holiday-star {{ font-size: 0.72rem; }}
    .day-num {{ font-size: 0.68rem; }}
    .price {{ font-size: 0.74rem; letter-spacing: -0.02em; }}
    .min-stay {{ font-size: 0.50rem; letter-spacing: -0.02em; margin-top: 1px; }}
    .endpoint-badge {{ font-size: 0.44rem; padding: 1px 2px; letter-spacing: 0; }}
    .day-cell.unavail.checkout-eligible {{ outline-width: 2px; outline-offset: -2px; }}
    .quote-card {{ padding: 10px 12px; }}
    .quote-grid {{ flex-direction: column; align-items: flex-start; gap: 8px; }}
    .quote-details {{ font-size: 0.78rem; }}
    .quote-right {{ width: 100%; justify-content: space-between; }}
    .quote-total {{ font-size: 1.1rem; }}
    .quote-btn {{ padding: 8px 12px; font-size: 0.8rem; }}
    .form-row {{ grid-template-columns: 1fr; gap: 8px; }}
    .form-submit-row {{ flex-direction: column; align-items: stretch; }}
    .monthly-holidays {{ padding: 8px 10px; font-size: 0.74rem; }}
    .holiday-list-title {{ font-size: 0.68rem; margin-bottom: 4px; }}
    .holiday-list {{ flex-direction: column; gap: 3px; }}
  }}
  .admin-nav-bar {{ display: none; background: #0f172a; color: #fff; padding: 16px 24px; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; margin-bottom: 20px; }}
  .admin-nav-brand {{ font-size: 1.25rem; font-weight: 900; letter-spacing: 0.05em; text-transform: uppercase; display: flex; align-items: center; gap: 10px; line-height: 1.2; }}
  .admin-nav-actions {{ display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }}
  .admin-nav-link {{ background: transparent; border: 1px solid #475569; color: #cbd5e1; padding: 7px 13px; border-radius: 6px; font-size: 0.82rem; font-weight: 700; text-decoration: none; cursor: pointer; white-space: nowrap; line-height: 1.2; font-family: inherit; }}
  .admin-nav-link:hover {{ border-color: #00c4b3; color: #00c4b3; }}
  .admin-nav-link.active {{ border-color: #00c4b3; color: #00c4b3; background: rgba(0, 196, 179, 0.12); }}
  body.standalone-mode {{ background: #f1f5f9; padding-bottom: 40px; }}
  body.standalone-mode .cal-container {{ width: calc(100% - 28px); }}
  @media (max-width: 650px) {{
    .admin-nav-bar {{ flex-direction: column; align-items: center; justify-content: center; padding: 12px 8px; gap: 10px; }}
    .admin-nav-brand {{ font-size: 1.05rem; justify-content: center; text-align: center; }}
    .admin-nav-actions {{ width: 100%; justify-content: center; flex-wrap: nowrap; gap: 5px; }}
    .admin-nav-link {{ padding: 6px 7px; font-size: 0.71rem; flex-shrink: 0; }}
  }}
  @media (max-width: 380px) {{
    .admin-nav-actions {{ gap: 3px; }}
    .admin-nav-link {{ padding: 5px 5px; font-size: 0.64rem; }}
  }}
</style>
</head>
<body>
<header class="admin-nav-bar" id="adminNavBar">
  <div class="admin-nav-brand">MAMMOTH CHARM</div>
  <div class="admin-nav-actions">
    <a href="direct_reservations.html" class="admin-nav-link">Admin</a>
    <a href="reservations.html" class="admin-nav-link">Reservations</a>
    <a href="pricing.html" class="admin-nav-link active">Pricing</a>
    <a href="calendar_cleaner.html" class="admin-nav-link">Cleaning</a>
    <button type="button" class="admin-nav-link" onclick="signOut()">Sign Out</button>
  </div>
</header>
<div class="cal-container">
  <div class="cal-header">
    <h2 class="cal-title" id="monthLabel">Loading...</h2>
    <div class="nav-btns">
      <button class="nav-btn" id="prevBtn" onclick="changeMonth(-1)" style="display: none;">&#8592; Prev</button>
      <button class="nav-btn" onclick="goToday()">Today</button>
      <button class="nav-btn" onclick="changeMonth(1)">Next &#8594;</button>
    </div>
  </div>
  <div class="legend">
    <div class="legend-items">
      <span class="legend-pill pill-avail">Available</span>
      <span class="legend-pill pill-unavail">Unavailable</span>
      <span class="pill-holiday">★ US Holiday</span>
    </div>
    <span class="updated-label">Updated: {updated_str}</span>
  </div>
  <div class="quote-prompt">
    <span id="promptText">Click an available Check-In and Check-Out date to calculate your instant stay quote.</span>
    <button class="clear-btn" id="clearBtn" onclick="clearSelection()">Clear Dates</button>
  </div>
  <div class="weekdays">
    <div>Sun</div><div>Mon</div><div>Tue</div><div>Wed</div><div>Thu</div><div>Fri</div><div>Sat</div>
  </div>
  <div class="days-grid" id="daysGrid"></div>

  <div class="quote-card" id="quoteCard">
    <div class="quote-grid" id="quoteGrid">
      <div class="quote-details" id="quoteDetails"></div>
      <div class="quote-right">
        <div class="quote-total" id="quoteTotal"></div>
        <button type="button" class="quote-btn" id="inquireBtn" onclick="toggleInquiryForm()">Inquire to Book</button>
      </div>
    </div>
    <div class="quote-error" id="quoteError" style="display: none;"></div>

    <form class="inquiry-form" id="inquiryForm" onsubmit="submitInquiry(event)">
      <div class="form-row">
        <input type="text" class="form-input" id="guestName" placeholder="Your Full Name *" required>
        <input type="email" class="form-input" id="guestEmail" placeholder="Your Email Address *" required>
        <input type="tel" class="form-input" id="guestPhone" placeholder="Phone Number *" required>
        <input type="number" class="form-input" id="guestCount" placeholder="Number of Guests *" min="1" max="20" required>
      </div>
      <div class="form-submit-row">
        <input type="text" class="form-input" id="guestNotes" placeholder="Optional notes or questions...">
        <button type="submit" class="submit-btn" id="submitBtn">Send Booking Request</button>
      </div>
      <div class="form-status" id="formStatus"></div>
    </form>
  </div>

  <div class="monthly-holidays" id="monthlyHolidays" style="display: none;"></div>
</div>

<script>
  const rawData = {records_json};
  const holidayCatalog = {holidays_json};
  const CLEANING_FEE = {CLEANING_FEE};
  const WEB3FORMS_KEY = "{WEB3FORMS_ACCESS_KEY}";
  const dataMap = {{}};
  rawData.forEach(item => {{ dataMap[item.date] = item; }});

  const now = new Date();
  const minYear = now.getFullYear();
  const minMonth = now.getMonth();
  let current = new Date(minYear, minMonth, 1);
  let checkInDate = null;
  let checkOutDate = null;
  let activeQuoteSummary = {{}};

  function parseLocal(dateStr) {{
    const [y, m, d] = dateStr.split('-').map(Number);
    return new Date(y, m - 1, d);
  }}
  function formatDisplayDate(dateStr) {{
    return parseLocal(dateStr).toLocaleDateString('en-US', {{ month: 'short', day: 'numeric', year: 'numeric' }});
  }}
  function getPrevDateStr(dateStr) {{
    const d = parseLocal(dateStr);
    d.setDate(d.getDate() - 1);
    return `${{d.getFullYear()}}-${{String(d.getMonth() + 1).padStart(2, '0')}}-${{String(d.getDate()).padStart(2, '0')}}`;
  }}
  function getOpenWindowAfter(checkInStr) {{
    if (!checkInStr || !dataMap[checkInStr]) return {{ firstUnavailableDate: null, openNightsCount: 0, maxMinStayInWindow: 1 }};
    const startObj = parseLocal(checkInStr);
    let openNights = 1;
    let maxMinStay = parseInt(dataMap[checkInStr].min_stay, 10) || 2;
    for (let i = 1; i <= 365; i++) {{
      const curr = new Date(startObj.getFullYear(), startObj.getMonth(), startObj.getDate() + i);
      const dKey = `${{curr.getFullYear()}}-${{String(curr.getMonth() + 1).padStart(2, '0')}}-${{String(curr.getDate()).padStart(2, '0')}}`;
      const dayInfo = dataMap[dKey];
      if (!dayInfo) return {{ firstUnavailableDate: null, openNightsCount: openNights, maxMinStayInWindow: maxMinStay }};
      if (!dayInfo.available) return {{ firstUnavailableDate: dKey, openNightsCount: openNights, maxMinStayInWindow: maxMinStay }};
      const dMin = parseInt(dayInfo.min_stay, 10) || 2;
      if (dMin > maxMinStay) maxMinStay = dMin;
      openNights++;
    }}
    return {{ firstUnavailableDate: null, openNightsCount: openNights, maxMinStayInWindow: maxMinStay }};
  }}
  function validateCheckInSelection(dateStr) {{
    const info = dataMap[dateStr];
    const reqMin = parseInt(info.min_stay, 10) || 2;
    const windowInfo = getOpenWindowAfter(dateStr);
    const effectiveReqMin = Math.max(reqMin, windowInfo.maxMinStayInWindow || reqMin);
    const quoteCard = document.getElementById("quoteCard");
    const quoteGrid = document.getElementById("quoteGrid");
    const errorBox = document.getElementById("quoteError");
    const inquiryForm = document.getElementById("inquiryForm");

    if (windowInfo.openNightsCount < effectiveReqMin && windowInfo.firstUnavailableDate) {{
      quoteCard.style.display = "block";
      quoteGrid.style.display = "none";
      inquiryForm.style.display = "none";
      errorBox.style.display = "block";
      errorBox.innerText = `Check-in on ${{formatDisplayDate(dateStr)}} does not meet the ${{effectiveReqMin}}-night minimum stay requirement because ${{formatDisplayDate(windowInfo.firstUnavailableDate)}} is already unavailable. Please select an earlier check-in date.`;
    }} else {{
      quoteCard.style.display = "none";
      errorBox.style.display = "none";
      inquiryForm.style.display = "none";
    }}
  }}
  function handleDayClick(dateStr) {{
    const info = dataMap[dateStr];
    if (!info) return;
    if (!checkInDate || (checkInDate && checkOutDate)) {{
      if (!info.available) return;
      checkInDate = dateStr;
      checkOutDate = null;
      document.getElementById("promptText").innerText = "";
      document.getElementById("clearBtn").style.display = "inline-block";
      validateCheckInSelection(checkInDate);
      renderCalendar();
      return;
    }}
    if (checkInDate && !checkOutDate) {{
      if (parseLocal(dateStr) <= parseLocal(checkInDate)) {{
        if (info.available) {{
          checkInDate = dateStr;
          document.getElementById("promptText").innerText = "";
          validateCheckInSelection(checkInDate);
        }} else {{
          clearSelection();
        }}
        renderCalendar();
        return;
      }}
      checkOutDate = dateStr;
      calculateQuote();
      renderCalendar();
    }}
  }}
  function clearSelection() {{
    checkInDate = null;
    checkOutDate = null;
    document.getElementById("promptText").innerText = "Click an available Check-In and Check-Out date to calculate your instant stay quote.";
    document.getElementById("clearBtn").style.display = "none";
    document.getElementById("quoteCard").style.display = "none";
    document.getElementById("inquiryForm").style.display = "none";
    renderCalendar();
  }}
  function toggleInquiryForm() {{
    const form = document.getElementById("inquiryForm");
    document.getElementById("formStatus").style.display = "none";
    form.style.display = (form.style.display === "block") ? "none" : "block";
  }}
  async function submitInquiry(e) {{
    e.preventDefault();
    const btn = document.getElementById("submitBtn");
    const status = document.getElementById("formStatus");
    btn.disabled = true;
    btn.innerText = "Sending...";
    const payload = {{
      access_key: WEB3FORMS_KEY,
      subject: `Direct Booking Inquiry: ${{activeQuoteSummary.dates}} — ${{document.getElementById("guestName").value}}`,
      from_name: "Mammoth Charm Booking Calendar",
      name: document.getElementById("guestName").value,
      email: document.getElementById("guestEmail").value,
      phone: document.getElementById("guestPhone").value,
      number_of_guests: document.getElementById("guestCount").value,
      requested_dates: activeQuoteSummary.dates,
      total_nights: activeQuoteSummary.nights,
      estimated_total: activeQuoteSummary.total,
      rate_breakdown: activeQuoteSummary.breakdown,
      guest_notes: document.getElementById("guestNotes").value || "None"
    }};
    try {{
      const response = await fetch("https://api.web3forms.com/submit", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json", "Accept": "application/json" }},
        body: JSON.stringify(payload)
      }});
      const result = await response.json();
      status.style.display = "block";
      if (response.status === 200) {{
        status.style.color = "#166534";
        status.innerText = "Booking inquiry sent. We will get back to you within 24 hours.";
        document.getElementById("inquiryForm").reset();
      }} else {{
        status.style.color = "#be123c";
        status.innerText = "Error sending request: " + (result.message || "Please try again.");
      }}
    }} catch (err) {{
      status.style.display = "block";
      status.style.color = "#be123c";
      status.innerText = "Network error. Please try again.";
    }}
    btn.disabled = false;
    btn.innerText = "Send Booking Request";
  }}
  function calculateQuote() {{
    const startObj = parseLocal(checkInDate);
    const endObj = parseLocal(checkOutDate);
    let curr = new Date(startObj);
    let nights = 0, accommodationTotal = 0, breakdownLines = [], hasBlocked = false;
    const checkInInfo = dataMap[checkInDate];
    let requiredMinStay = parseInt(checkInInfo.min_stay, 10) || 1;
    let maxMinStayDate = checkInDate;

    while (curr < endObj) {{
      const dKey = `${{curr.getFullYear()}}-${{String(curr.getMonth() + 1).padStart(2, '0')}}-${{String(curr.getDate()).padStart(2, '0')}}`;
      const dayData = dataMap[dKey];
      if (!dayData || !dayData.available) {{ hasBlocked = true; break; }}
      const dayMinStay = parseInt(dayData.min_stay, 10) || 1;
      if (dayMinStay > requiredMinStay) {{ requiredMinStay = dayMinStay; maxMinStayDate = dKey; }}
      const price = parseFloat(dayData.price);
      accommodationTotal += price;
      breakdownLines.push(`${{dKey}}: $${{price}}`);
      nights++;
      curr.setDate(curr.getDate() + 1);
    }}

    const quoteCard = document.getElementById("quoteCard");
    const quoteGrid = document.getElementById("quoteGrid");
    const errorBox = document.getElementById("quoteError");
    quoteCard.style.display = "block";
    document.getElementById("inquiryForm").style.display = "none";

    if (hasBlocked) {{
      quoteGrid.style.display = "none";
      errorBox.style.display = "block";
      errorBox.innerText = "Selected range includes nights that are already unavailable. Please select an open date range.";
      return;
    }}
    if (nights < requiredMinStay) {{
      quoteGrid.style.display = "none";
      errorBox.style.display = "block";
      errorBox.innerText = maxMinStayDate === checkInDate
        ? `Minimum stay starting on ${{formatDisplayDate(checkInDate)}} is ${{requiredMinStay}} nights (you selected ${{nights}} night${{nights > 1 ? 's' : ''}}).`
        : `Minimum stay for your selected dates is ${{requiredMinStay}} nights because ${{formatDisplayDate(maxMinStayDate)}} requires a ${{requiredMinStay}}-night minimum stay (you selected ${{nights}} night${{nights > 1 ? 's' : ''}}).`;
      return;
    }}

    errorBox.style.display = "none";
    quoteGrid.style.display = "flex";
    const grandTotal = accommodationTotal + CLEANING_FEE;
    const datesLabel = `${{formatDisplayDate(checkInDate)}} to ${{formatDisplayDate(checkOutDate)}}`;
    document.getElementById("quoteDetails").innerHTML = `<strong>${{formatDisplayDate(checkInDate)}} &rarr; ${{formatDisplayDate(checkOutDate)}}</strong> (${{nights}} Nights)<br>Nightly Subtotal: <strong>$${{accommodationTotal.toLocaleString()}}</strong> + Cleaning Fee: <strong>$${{CLEANING_FEE}}</strong>`;
    document.getElementById("quoteTotal").innerText = `Total: $${{grandTotal.toLocaleString()}}`;
    activeQuoteSummary = {{
      dates: datesLabel, nights: `${{nights}} Nights`,
      total: `$${{grandTotal.toLocaleString()}} ($${{accommodationTotal.toLocaleString()}} Nightly Subtotal + $${{CLEANING_FEE}} Cleaning Fee)`,
      breakdown: breakdownLines.join(" | ")
    }};
  }}
  function renderCalendar() {{
    const year = current.getFullYear(), month = current.getMonth();
    const monthNames = ["January","February","March","April","May","June","July","August","September","October","November","December"];
    document.getElementById("monthLabel").innerText = monthNames[month] + " " + year;
    document.getElementById("prevBtn").style.display = (year < minYear || (year === minYear && month <= minMonth)) ? "none" : "inline-block";

    const firstDay = new Date(year, month, 1).getDay();
    const daysInMonth = new Date(year, month + 1, 0).getDate();
    const grid = document.getElementById("daysGrid");
    grid.innerHTML = "";
    let currentMonthHolidays = [];

    let eligibleTurnaroundDate = null;
    if (checkInDate && !checkOutDate && dataMap[checkInDate]) {{
      const reqMin = parseInt(dataMap[checkInDate].min_stay, 10) || 2;
      const winInfo = getOpenWindowAfter(checkInDate);
      if (winInfo.openNightsCount >= Math.max(reqMin, winInfo.maxMinStayInWindow || reqMin)) {{
        eligibleTurnaroundDate = winInfo.firstUnavailableDate;
      }}
    }}

    for (let i = 0; i < firstDay; i++) {{
      const empty = document.createElement("div");
      empty.className = "day-cell empty";
      grid.appendChild(empty);
    }}

    for (let d = 1; d <= daysInMonth; d++) {{
      const cell = document.createElement("div");
      const dateStr = `${{year}}-${{String(month + 1).padStart(2, '0')}}-${{String(d).padStart(2, '0')}}`;
      const info = dataMap[dateStr];
      const prevInfo = dataMap[getPrevDateStr(dateStr)];
      const holidayName = (info && info.holiday) ? info.holiday : (holidayCatalog[dateStr] || "");
      let contentHtml = "", starHtml = "";

      if (holidayName) {{
        starHtml = `<span class="holiday-star" title="${{holidayName}}">★</span>`;
        currentMonthHolidays.push({{ day: d, name: holidayName }});
      }}

      const isCheckIn = (dateStr === checkInDate), isCheckOut = (dateStr === checkOutDate);
      const isInRange = (checkInDate && checkOutDate) && (parseLocal(dateStr) > parseLocal(checkInDate) && parseLocal(dateStr) < parseLocal(checkOutDate));

      if (!info) {{
        cell.className = "day-cell empty";
      }} else if (!info.available) {{
        cell.className = "day-cell unavail";
        if (prevInfo && prevInfo.available) cell.classList.add("turnaround-checkin-booked");
        else if (!prevInfo) cell.classList.add("turnaround-past-booked");
        if (dateStr === eligibleTurnaroundDate) {{
          cell.classList.add("checkout-eligible");
          cell.onclick = () => handleDayClick(dateStr);
        }}
        if (isCheckOut) {{
          cell.classList.add("selected-endpoint");
          contentHtml = `<div class="day-content"><span class="endpoint-badge">CHECK-OUT</span></div>`;
        }}
      }} else {{
        cell.className = "day-cell avail";
        cell.onclick = () => handleDayClick(dateStr);
        if (prevInfo && !prevInfo.available) cell.classList.add("turnaround-checkout-avail");
        let subLabel = `<span class="min-stay">${{info.min_stay}} Night Min</span>`;
        if (isCheckIn) {{ cell.classList.add("selected-endpoint"); subLabel = `<span class="endpoint-badge">CHECK-IN</span>`; }}
        else if (isCheckOut) {{ cell.classList.add("selected-endpoint"); subLabel = `<span class="endpoint-badge">CHECK-OUT</span>`; }}
        else if (isInRange) {{ cell.classList.add("in-range"); }}
        contentHtml = `<div class="day-content"><span class="price">$${{info.price}}</span>${{subLabel}}</div>`;
      }}
      cell.innerHTML = `<div class="day-top">${{starHtml}}<span class="day-num">${{d}}</span></div>${{contentHtml}}`;
      grid.appendChild(cell);
    }}

    const trailingEmpty = (7 - ((firstDay + daysInMonth) % 7)) % 7;
    for (let i = 0; i < trailingEmpty; i++) {{
      const empty = document.createElement("div");
      empty.className = "day-cell empty";
      grid.appendChild(empty);
    }}

    const holidayContainer = document.getElementById("monthlyHolidays");
    if (currentMonthHolidays.length > 0) {{
      holidayContainer.innerHTML = `<div class="holiday-list-title">${{monthNames[month]}} Holidays</div><ul class="holiday-list">${{currentMonthHolidays.map(h => `<li class="holiday-item"><span style="color:var(--star-color);">★</span> ${{monthNames[month]}} ${{h.day}}: ${{h.name}}</li>`).join("")}}</ul>`;
      holidayContainer.style.display = "block";
    }} else {{
      holidayContainer.style.display = "none";
    }}
  }}
  function changeMonth(delta) {{
    const nextDate = new Date(current.getFullYear(), current.getMonth() + delta, 1);
    if (nextDate.getFullYear() < minYear || (nextDate.getFullYear() === minYear && nextDate.getMonth() < minMonth)) return;
    current = nextDate;
    renderCalendar();
  }}
  function goToday() {{ current = new Date(minYear, minMonth, 1); renderCalendar(); }}
  function signOut() {{
    try {{
      localStorage.removeItem("mc_admin_user");
      localStorage.removeItem("mc_admin_pass");
      localStorage.removeItem("mc_admin_pat");
    }} catch (e) {{}}
    window.location.href = "direct_reservations.html";
  }}
  try {{
    const isStandalone = (window.self === window.top);
    const fromAdmin = (new URLSearchParams(window.location.search).get("from") === "admin");
    if (isStandalone || fromAdmin) {{
      document.getElementById("adminNavBar").style.display = "flex";
      document.body.classList.add("standalone-mode");
    }}
  }} catch (e) {{}}
  renderCalendar();
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# 4. Dedicated Cleaner Turnover Schedule Dashboard Builder (calendar_cleaner.html)
# ---------------------------------------------------------------------------
class CleanerCalendarBuilder:
    def __init__(self, title: str = "Cleaning Schedule"):
        self.title = title

    def _build_cleaner_dataset(
        self,
        event_blocks: List[Dict[str, str]],
        raw_booked_dates: Set[str]
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        today = datetime.now(ZoneInfo(TIMEZONE_STR)).date() if ZoneInfo else (datetime.utcnow() - timedelta(hours=7)).date()
        active_start = today
        end_window = active_start + timedelta(days=365)

        holiday_catalog = {}
        for y in range(today.year, today.year + 3):
            holiday_catalog.update(calculate_us_holidays(y))

        all_blocks: List[Dict[str, str]] = []
        for b in event_blocks:
            s_obj = datetime.strptime(b["start"], "%Y-%m-%d").date()
            e_obj = datetime.strptime(b["end"], "%Y-%m-%d").date()
            if e_obj <= s_obj:
                continue
            all_blocks.append({
                "start": s_obj.strftime("%Y-%m-%d"),
                "end": e_obj.strftime("%Y-%m-%d"),
                "checkin_time": b.get("checkin_time", DEFAULT_CHECKIN_TIME),
                "checkout_time": b.get("checkout_time", DEFAULT_CHECKOUT_TIME),
                "label": b.get("label", "Reserved")
            })

        if not all_blocks and raw_booked_dates:
            future_dates = sorted([d for d in raw_booked_dates if datetime.strptime(d, "%Y-%m-%d").date() >= active_start])
            if future_dates:
                b_start = future_dates[0]
                prev_d = datetime.strptime(b_start, "%Y-%m-%d").date()
                for d_str in future_dates[1:]:
                    curr_d = datetime.strptime(d_str, "%Y-%m-%d").date()
                    if (curr_d - prev_d).days > 1:
                        all_blocks.append({"start": b_start, "end": (prev_d + timedelta(days=1)).strftime("%Y-%m-%d"), "label": "Booked"})
                        b_start = d_str
                    prev_d = curr_d
                all_blocks.append({"start": b_start, "end": (prev_d + timedelta(days=1)).strftime("%Y-%m-%d"), "label": "Booked"})

        all_blocks.sort(key=lambda x: (x["start"], x["end"]))
        checkin_dates: Set[str] = set()
        checkout_dates: Set[str] = set()
        occupied_nights: Set[str] = set()

        for b in all_blocks:
            s_obj = datetime.strptime(b["start"], "%Y-%m-%d").date()
            e_obj = datetime.strptime(b["end"], "%Y-%m-%d").date()
            if e_obj < active_start:
                continue
            checkin_dates.add(b["start"])
            checkout_dates.add(b["end"])
            c_obj = max(s_obj, active_start)
            while c_obj < e_obj:
                occupied_nights.add(c_obj.strftime("%Y-%m-%d"))
                c_obj += timedelta(days=1)

        daily_records: List[Dict[str, Any]] = []
        curr = active_start
        while curr <= end_window:
            d_str = curr.strftime("%Y-%m-%d")
            is_in, is_out, is_occ = d_str in checkin_dates, d_str in checkout_dates, d_str in occupied_nights
            if is_in and is_out:
                day_state = "SAME_DAY_TURNOVER"
            elif is_in:
                day_state = "CHECK_IN"
            elif is_out and not is_occ:
                day_state = "CHECK_OUT"
            elif is_occ:
                day_state = "BOOKED"
            else:
                day_state = "OPEN"
            daily_records.append({"date": d_str, "state": day_state, "holiday": holiday_catalog.get(d_str, "")})
            curr += timedelta(days=1)

        upcoming_windows: List[Dict[str, Any]] = []
        for idx, b in enumerate(all_blocks):
            co_str = b["end"]
            co_time = b.get("checkout_time", DEFAULT_CHECKOUT_TIME)
            co_date = datetime.strptime(co_str, "%Y-%m-%d").date()
            next_block = next((nb for nb in all_blocks[idx + 1:] if nb["start"] >= co_str), None)
            next_ci_str = next_block["start"] if next_block else None
            next_ci_time = next_block.get("checkin_time", DEFAULT_CHECKIN_TIME) if next_block else DEFAULT_CHECKIN_TIME
            if next_ci_str == co_str:
                if co_date >= today:
                    upcoming_windows.append({
                        "type": "SAME_DAY",
                        "checkout_date": co_str,
                        "checkout_time": co_time,
                        "next_checkin_date": next_ci_str,
                        "next_checkin_time": next_ci_time,
                        "gap_days": 0
                    })
            elif next_ci_str:
                next_ci_date = datetime.strptime(next_ci_str, "%Y-%m-%d").date()
                if next_ci_date >= today:
                    gap_days = (next_ci_date - co_date).days
                    upcoming_windows.append({
                        "type": "WINDOW",
                        "checkout_date": co_str,
                        "checkout_time": co_time,
                        "next_checkin_date": next_ci_str,
                        "next_checkin_time": next_ci_time,
                        "gap_days": gap_days
                    })
            else:
                if co_date >= today - timedelta(days=14):
                    upcoming_windows.append({
                        "type": "OPEN_ENDED",
                        "checkout_date": co_str,
                        "checkout_time": co_time,
                        "next_checkin_date": None,
                        "next_checkin_time": None,
                        "gap_days": None
                    })
            if len(upcoming_windows) >= 8:
                break

        return daily_records, upcoming_windows

    def build_html(self, event_blocks: List[Dict[str, str]], raw_booked_dates: Set[str]) -> str:
        daily_records, upcoming_windows = self._build_cleaner_dataset(event_blocks, raw_booked_dates)
        records_json = json.dumps(daily_records)
        windows_json = json.dumps(upcoming_windows)
        now_local = datetime.now(ZoneInfo(TIMEZONE_STR)) if ZoneInfo else datetime.utcnow() - timedelta(hours=7)
        es_months_short = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
        time_str = now_local.strftime('%I:%M %p').lstrip('0').lower()
        updated_str_en = f"{now_local.strftime('%b %d, %Y')} at {time_str}"
        updated_str_es = f"{now_local.day} {es_months_short[now_local.month - 1]} {now_local.year}, {time_str}"
        updated_json = json.dumps({"en": f"Updated: {updated_str_en}", "es": f"Actualizado: {updated_str_es}"})

        holiday_map = {}
        for y in range(now_local.year, now_local.year + 3):
            holiday_map.update(calculate_us_holidays(y))
        holidays_json = json.dumps(holiday_map)

        cleaning_status_data: Dict[str, Any] = {}
        cs_path = CLEANING_STATUS_FILE if os.path.exists(CLEANING_STATUS_FILE) else LEGACY_CLEANING_STATUS_FILE
        if os.path.exists(cs_path):
            try:
                with open(cs_path, "r", encoding="utf-8") as cf:
                    loaded_cs = json.load(cf)
                if isinstance(loaded_cs, dict):
                    cleaning_status_data = loaded_cs
            except Exception as e:
                logger.warning(f"Failed to read {cs_path}: {e}")
        cleaning_status_json = json.dumps(cleaning_status_data)

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{self.title}</title>
<style>
  :root {{
    --bg-open: #dcfce7; --border-open: #86efac; --text-open: #166534;
    --bg-booked: #ffe4e6; --border-booked: #fda4af; --text-booked: #9f1239;
    --bg-turnover: #fef3c7; --border-turnover: #f59e0b; --text-turnover: #92400e;
    --grid-line: #cbd5e1; --bg-past: #f8fafc; --header-bg: #00c4b3;
    --header-text: #0f172a; --star-color: #0f172a;
  }}
  * {{ box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
  body {{ margin: 0; padding: 0; background: transparent; color: #1e293b; overflow-x: hidden; width: 100%; }}
  .dashboard-wrap {{ width: 100%; max-width: 900px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }}
  .page-banner {{ position: relative; text-align: center; padding: 18px 12px 4px; }}
  .page-banner-title {{ font-size: 1.85rem; font-weight: 900; color: #00a89a; text-transform: uppercase; letter-spacing: 0.03em; margin: 0 0 4px; }}
  .page-banner-sub {{ font-size: 0.98rem; color: #475569; font-weight: 600; margin: 0; }}
  .lang-toggle {{ position: absolute; right: 0; top: 50%; transform: translateY(-50%); display: inline-flex; align-items: center; background: #0f172a; border-radius: 999px; padding: 3px; gap: 2px; box-shadow: 0 2px 6px rgba(15, 23, 42, 0.14); }}
  .lang-btn {{ border: none; background: transparent; color: #cbd5e1; font-size: 0.78rem; font-weight: 800; letter-spacing: 0.04em; padding: 6px 11px; border-radius: 999px; cursor: pointer; transition: background 0.15s, color 0.15s; line-height: 1; }}
  .lang-btn:hover {{ color: #ffffff; }}
  .lang-btn.active {{ background: #00c4b3; color: #0f172a; }}
  .windows-card {{ border: 1px solid #cbd5e1; border-radius: 6px; background: #ffffff; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.05); }}
  .windows-header {{ background: #0f172a; color: #ffffff; padding: 12px 18px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; }}
  .windows-title {{ font-size: 1.05rem; font-weight: 800; margin: 0; letter-spacing: 0.02em; text-transform: uppercase; }}
  .windows-list {{ padding: 12px 16px; display: flex; flex-direction: column; gap: 8px; }}
  .window-row {{ display: flex; justify-content: space-between; align-items: center; padding: 10px 12px; border-radius: 6px; border: 1px solid #e2e8f0; background: #f8fafc; gap: 10px; flex-wrap: wrap; }}
  .window-row.urgent {{ background: #fffbeb; border: 1.5px solid #f59e0b; }}
  .window-row.ready {{ background: #f0fdf4; border: 1.5px solid #22c55e; }}
  .window-row.cleaned {{ background: #f1f5f9; border: 1px solid #cbd5e1; }}
  .win-badge {{ font-size: 0.72rem; font-weight: 800; padding: 4px 8px; border-radius: 4px; text-transform: uppercase; white-space: nowrap; }}
  .win-badge.urgent {{ background: #f59e0b; color: #0f172a; }}
  .win-badge.ready {{ background: #16a34a; color: #ffffff; }}
  .win-badge.cleaned {{ background: #0f766e; color: #ffffff; }}
  .win-badge.normal {{ background: var(--bg-open); color: var(--text-open); border: 1px solid var(--border-open); }}
  .win-badge.time-alert {{ background: #fff7ed; color: #c2410c; border: 1.5px solid #f97316; }}
  .win-badges {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }}
  .time-mod-pill {{ display: inline-block; background: #fef3c7; color: #92400e; border: 1.5px solid #f59e0b; border-radius: 4px; padding: 0 5px; font-weight: 900; }}
  .win-details {{ font-size: 0.86rem; color: #1e293b; font-weight: 600; flex: 1; min-width: 200px; }}
  .win-right {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }}
  .win-meta {{ font-size: 0.78rem; color: #475569; font-weight: 700; white-space: nowrap; }}
  .win-action-btn {{ border: 1px solid #0f766e; background: #ffffff; color: #0f766e; font-size: 0.74rem; font-weight: 800; padding: 5px 10px; border-radius: 5px; cursor: pointer; white-space: nowrap; transition: all 0.15s; }}
  .win-action-btn:hover {{ background: #0f766e; color: #ffffff; }}
  .win-action-btn.undo {{ border-color: #94a3b8; color: #475569; }}
  .win-action-btn.undo:hover {{ background: #475569; color: #ffffff; }}
  .win-action-btn:disabled {{ opacity: 0.55; cursor: wait; }}
  .clean-toast {{ display: none; margin: 10px 16px 0; padding: 8px 12px; border-radius: 6px; font-size: 0.8rem; font-weight: 700; }}
  .clean-toast.ok {{ display: block; background: #f0fdf4; color: #166534; border: 1px solid #86efac; }}
  .clean-toast.err {{ display: block; background: #fef2f2; color: #dc2626; border: 1px solid #fca5a5; }}
  .cal-container {{ width: 100%; border: 1px solid #cbd5e1; border-radius: 6px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.05); background: #ffffff; }}
  .cal-header {{ display: flex; justify-content: space-between; align-items: center; padding: 14px 18px; background: #0f172a; color: #ffffff; }}
  .cal-title {{ font-size: 1.35rem; font-weight: 800; margin: 0; color: #ffffff; letter-spacing: -0.01em; }}
  .nav-btns {{ display: flex; gap: 8px; align-items: center; }}
  .nav-btn {{ background: #00c4b3; border: none; color: #0f172a; padding: 8px 14px; border-radius: 6px; cursor: pointer; font-weight: 700; font-size: 0.88rem; transition: background 0.15s; white-space: nowrap; }}
  .nav-btn:hover {{ background: #00a89a; }}
  .legend {{ display: flex; gap: 10px; padding: 10px 18px; background: #f8fafc; border-bottom: 1px solid #e2e8f0; align-items: center; justify-content: space-between; flex-wrap: wrap; }}
  .legend-items {{ display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }}
  .legend-pill {{ display: inline-flex; align-items: center; padding: 4px 9px; border-radius: 4px; font-size: 0.76rem; font-weight: 700; }}
  .pill-open {{ background: var(--bg-open); color: var(--text-open); border: 1px solid var(--border-open); }}
  .pill-booked {{ background: var(--bg-booked); color: #be123c; border: 1px solid var(--border-booked); }}
  .pill-turnover {{ background: var(--bg-turnover); color: var(--text-turnover); border: 1px solid var(--border-turnover); }}
  .pill-holiday {{ background: transparent; color: var(--star-color); font-weight: 800; font-size: 0.8rem; padding: 0 2px; }}
  .updated-label {{ color: #64748b; font-size: 0.74rem; font-weight: 500; }}
  .weekdays {{ display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); background: #f1f5f9; border-bottom: 1px solid #e2e8f0; text-align: center; font-weight: 700; font-size: 0.8rem; padding: 8px 0; color: #334155; }}
  .days-grid {{ display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 1px; background: var(--grid-line); }}
  .day-cell {{ min-height: 74px; background: #fff; padding: 6px; display: flex; flex-direction: column; justify-content: space-between; user-select: none; min-width: 0; overflow: hidden; }}
  .day-cell.empty {{ background: var(--bg-past); }}
  .day-cell.state-open {{ background: var(--bg-open); }}
  .day-cell.state-booked {{ background: var(--bg-booked); }}
  .day-cell.state-checkin {{ background: linear-gradient(135deg, var(--bg-open) 50%, var(--bg-booked) 50%); }}
  .day-cell.state-checkin-past {{ background: linear-gradient(135deg, var(--bg-past) 50%, var(--bg-booked) 50%); }}
  .day-cell.state-checkout {{ background: linear-gradient(135deg, var(--bg-booked) 50%, var(--bg-open) 50%); }}
  .day-cell.state-turnover {{
    background: linear-gradient(
      135deg,
      var(--bg-turnover) calc(50% - 0.75px),
      var(--border-turnover) calc(50% - 0.75px),
      var(--border-turnover) calc(50% + 0.75px),
      var(--bg-turnover) calc(50% + 0.75px)
    );
  }}
  .day-top {{ display: flex; justify-content: space-between; align-items: flex-start; width: 100%; height: 16px; }}
  .holiday-star {{ font-size: 1rem; color: var(--star-color); line-height: 1; }}
  .day-num {{ font-size: 0.85rem; font-weight: 700; text-align: right; color: #334155; margin-left: auto; line-height: 1; }}
  .monthly-holidays {{ background: #f8fafc; padding: 12px 18px; font-size: 0.85rem; color: #334155; border-top: 1px solid #cbd5e1; }}
  .holiday-list-title {{ font-weight: 800; margin-bottom: 6px; color: #0f172a; text-transform: uppercase; font-size: 0.75rem; letter-spacing: 0.05em; }}
  .holiday-list {{ margin: 0; padding: 0; list-style: none; display: flex; flex-wrap: wrap; gap: 12px 24px; }}
  .holiday-item {{ display: flex; align-items: center; gap: 6px; font-weight: 500; }}
  @media (max-width: 650px) {{
    .page-banner {{ padding: 14px 12px 4px; }}
    .page-banner-title {{ font-size: 1.35rem; }}
    .page-banner-sub {{ font-size: 0.84rem; }}
    .lang-toggle {{ position: static; transform: none; margin-top: 10px; }}
    .lang-btn {{ font-size: 0.72rem; padding: 5px 10px; }}
    .windows-header {{ padding: 10px 12px; }}
    .windows-title {{ font-size: 0.92rem; }}
    .windows-list {{ padding: 10px; gap: 6px; }}
    .window-row {{ padding: 8px 10px; gap: 6px; }}
    .win-badge {{ font-size: 0.64rem; padding: 3px 6px; }}
    .win-details {{ font-size: 0.78rem; min-width: 100%; }}
    .win-meta {{ font-size: 0.72rem; }}
    .cal-header {{ padding: 10px 12px; gap: 6px; }}
    .cal-title {{ font-size: 1.05rem; }}
    .nav-btns {{ gap: 4px; }}
    .nav-btn {{ padding: 6px 9px; font-size: 0.74rem; border-radius: 5px; }}
    .legend {{ padding: 8px 10px; gap: 6px; }}
    .legend-items {{ gap: 5px; }}
    .legend-pill {{ padding: 3px 6px; font-size: 0.65rem; }}
    .pill-holiday {{ font-size: 0.7rem; }}
    .updated-label {{ font-size: 0.65rem; width: 100%; }}
    .weekdays {{ font-size: 0.68rem; padding: 5px 0; }}
    .day-cell {{ min-height: 52px; padding: 3px 2px; }}
    .day-top {{ height: 12px; }}
    .holiday-star {{ font-size: 0.72rem; }}
    .day-num {{ font-size: 0.68rem; }}
    .monthly-holidays {{ padding: 8px 10px; font-size: 0.74rem; }}
    .holiday-list-title {{ font-size: 0.68rem; margin-bottom: 4px; }}
    .holiday-list {{ flex-direction: column; gap: 3px; }}
  }}
  .admin-nav-bar {{ display: none; background: #0f172a; color: #fff; padding: 16px 24px; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; }}
  .admin-nav-brand {{ font-size: 1.25rem; font-weight: 900; letter-spacing: 0.05em; text-transform: uppercase; display: flex; align-items: center; gap: 10px; line-height: 1.2; }}
  .admin-nav-actions {{ display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }}
  .admin-nav-link {{ background: transparent; border: 1px solid #475569; color: #cbd5e1; padding: 7px 13px; border-radius: 6px; font-size: 0.82rem; font-weight: 700; text-decoration: none; cursor: pointer; white-space: nowrap; line-height: 1.2; font-family: inherit; }}
  .admin-nav-link:hover {{ border-color: #00c4b3; color: #00c4b3; }}
  .admin-nav-link.active {{ border-color: #00c4b3; color: #00c4b3; background: rgba(0, 196, 179, 0.12); }}
  body.standalone-mode {{ background: #f1f5f9; padding-bottom: 40px; }}
  body.standalone-mode .dashboard-wrap {{ padding: 0 14px; }}
  @media (max-width: 650px) {{
    .admin-nav-bar {{ flex-direction: column; align-items: center; justify-content: center; padding: 12px 8px; gap: 10px; }}
    .admin-nav-brand {{ font-size: 1.05rem; justify-content: center; text-align: center; }}
    .admin-nav-actions {{ width: 100%; justify-content: center; flex-wrap: nowrap; gap: 5px; }}
    .admin-nav-link {{ padding: 6px 7px; font-size: 0.71rem; flex-shrink: 0; }}
  }}
  @media (max-width: 380px) {{
    .admin-nav-actions {{ gap: 3px; }}
    .admin-nav-link {{ padding: 5px 5px; font-size: 0.64rem; }}
  }}
</style>
</head>
<body>
<header class="admin-nav-bar" id="adminNavBar">
  <div class="admin-nav-brand">MAMMOTH CHARM</div>
  <div class="admin-nav-actions">
    <a href="direct_reservations.html" class="admin-nav-link">Admin</a>
    <a href="reservations.html" class="admin-nav-link">Reservations</a>
    <a href="pricing.html" class="admin-nav-link">Pricing</a>
    <a href="calendar_cleaner.html" class="admin-nav-link active">Cleaning</a>
    <button type="button" class="admin-nav-link" onclick="signOut()">Sign Out</button>
  </div>
</header>
<div class="dashboard-wrap">

  <div class="page-banner">
    <h1 class="page-banner-title" id="bannerTitle">CLEANING SCHEDULE</h1>
    <p class="page-banner-sub" id="bannerSub">Live Turnover &amp; Availability Calendar</p>
    <div class="lang-toggle" role="group" aria-label="Language">
      <button type="button" class="lang-btn active" id="langBtnEn" onclick="setLanguage('en')" aria-pressed="true">EN</button>
      <button type="button" class="lang-btn" id="langBtnEs" onclick="setLanguage('es')" aria-pressed="false">ES</button>
    </div>
  </div>

  <div class="windows-card">
    <div class="windows-header">
      <h2 class="windows-title" id="windowsTitle">Cleaning Schedule</h2>
    </div>
    <div id="cleanToast" class="clean-toast"></div>
    <div class="windows-list" id="windowsList"></div>
  </div>

  <div class="cal-container">
    <div class="cal-header">
      <h2 class="cal-title" id="monthLabel">Loading...</h2>
      <div class="nav-btns">
        <button class="nav-btn" id="prevBtn" onclick="changeMonth(-1)" style="display: none;">&#8592; Prev</button>
        <button class="nav-btn" id="todayBtn" onclick="goToday()">Today</button>
        <button class="nav-btn" id="nextBtn" onclick="changeMonth(1)">Next &#8594;</button>
      </div>
    </div>
    <div class="legend">
      <div class="legend-items">
        <span class="legend-pill pill-open" id="legendOpen">Open</span>
        <span class="legend-pill pill-booked" id="legendBooked">Reserved</span>
        <span class="legend-pill pill-turnover" id="legendTurnover">Same-Day Turnover</span>
        <span class="pill-holiday" id="legendHoliday">★ US Holiday</span>
      </div>
      <span class="updated-label" id="updatedLabel">Updated: {updated_str_en}</span>
    </div>
    <div class="weekdays" id="weekdaysRow">
      <div>Sun</div><div>Mon</div><div>Tue</div><div>Wed</div><div>Thu</div><div>Fri</div><div>Sat</div>
    </div>
    <div class="days-grid" id="daysGrid"></div>
    <div class="monthly-holidays" id="monthlyHolidays" style="display: none;"></div>
  </div>

</div>

<script>
  const rawData = {records_json};
  const upcomingWindows = {windows_json};
  const holidayCatalog = {holidays_json};
  const updatedText = {updated_json};
  const initialCleaningStatus = {cleaning_status_json};
  const GITHUB_OWNER = "davidvargas72";
  const GITHUB_REPO = "mammothcharm";
  const CLEANING_STATUS_PATH = "docs/cleaning_status.json";
  const CLEANING_STATUS_PUBLIC_URL = "cleaning_status.json";
  let cleaningStatus = Object.assign({{}}, initialCleaningStatus);
  let cleaningStatusSha = null;
  let toastTimer = null;
  const dataMap = {{}};
  rawData.forEach(item => {{ dataMap[item.date] = item; }});

  const LANG_STORAGE_KEY = "mc_cleaner_lang";
  const I18N = {{
    en: {{
      docTitle: "Cleaning Schedule",
      bannerTitle: "CLEANING SCHEDULE",
      bannerSub: "Live Turnover & Availability Calendar",
      windowsTitle: "Cleaning Schedule",
      prevBtn: "\u2190 Prev",
      todayBtn: "Today",
      nextBtn: "Next \u2192",
      legendOpen: "Open",
      legendBooked: "Reserved",
      legendTurnover: "Same-Day Turnover",
      legendHoliday: "\u2605 US Holiday",
      weekdays: ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"],
      months: ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"],
      monthsShort: ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
      noCheckouts: "No upcoming check-outs currently scheduled.",
      sameDayBadge: "SAME-DAY TURNOVER",
      sameDayTodayBadge: "SAME-DAY TODAY",
      dueTodayBadge: "DUE TODAY",
      readyToCleanBadge: "READY TO CLEAN",
      cleanedBadge: "CLEANED \u2713",
      sameDayClean: "Clean between",
      sameDayMeta: (timeText) => `Guests Check-In at ${{timeText}}`,
      dueTodayMeta: (timeText) => `Guests Check-In today at ${{timeText}}`,
      cleanByMeta: (dateText, timeText) => `Clean by ${{dateText}} at ${{timeText}}`,
      cleanedMeta: "Cleaned & Ready",
      cleanedBeforeMeta: (dateText, timeText) => `Cleaned \u00b7 Check-In ${{dateText}} at ${{timeText}}`,
      lateCheckOutBadge: (timeText) => `LATE CHECK-OUT (${{timeText.toUpperCase()}})`,
      earlyCheckOutBadge: (timeText) => `EARLY CHECK-OUT (${{timeText.toUpperCase()}})`,
      earlyCheckInBadge: (timeText) => `EARLY CHECK-IN (${{timeText.toUpperCase()}})`,
      lateCheckInBadge: (timeText) => `LATE CHECK-IN (${{timeText.toUpperCase()}})`,
      markCleanedBtn: "Mark Cleaned \u2713",
      undoCleanedBtn: "Undo",
      savingBtn: "Saving...",
      toastCleaned: "Marked as CLEANED. All viewers will see the update within ~30 seconds.",
      toastUndone: "Reverted to Ready to Clean. All viewers will see the update within ~30 seconds.",
      dayWindowBadge: (n) => `${{n}}-DAY WINDOW`,
      checkOutLabel: "Check-Out:",
      checkInLabel: "Check-In:",
      atTimeFor: (_hhmm) => "at",
      daysAvailableMeta: (n) => `${{n}} ${{n === 1 ? "Day" : "Days"}} Available to Clean`,
      openWindowBadge: "OPEN WINDOW",
      openAfterward: "Open calendar afterward",
      flexibleClean: "Flexible Clean",
      holidaysHeading: (monthName) => `${{monthName}} Holidays`,
      holidayItemDate: (monthName, day) => `${{monthName}} ${{day}}`,
      formatShortDate: (dow, m, d, t) => `${{t.weekdays[dow]}}, ${{t.monthsShort[m]}} ${{d}}`,
      holidays: {{}}
    }},
    es: {{
      docTitle: "Horario de Limpieza",
      bannerTitle: "HORARIO DE LIMPIEZA",
      bannerSub: "Calendario en Vivo de Limpieza y Disponibilidad",
      windowsTitle: "Horario de Limpieza",
      prevBtn: "\u2190 Ant",
      todayBtn: "Hoy",
      nextBtn: "Sig \u2192",
      legendOpen: "Disponible",
      legendBooked: "Reservado",
      legendTurnover: "Mismo D\u00eda",
      legendHoliday: "\u2605 Feriado EE. UU.",
      weekdays: ["Dom", "Lun", "Mar", "Mi\u00e9", "Jue", "Vie", "S\u00e1b"],
      months: ["Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"],
      monthsShort: ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"],
      noCheckouts: "No hay salidas pr\u00f3ximas programadas.",
      sameDayBadge: "CAMBIO EL MISMO D\u00cdA",
      sameDayTodayBadge: "HOY MISMO D\u00cdA",
      dueTodayBadge: "VENCE HOY",
      readyToCleanBadge: "LISTO PARA LIMPIAR",
      cleanedBadge: "LIMPIO \u2713",
      sameDayClean: "Limpiar entre",
      sameDayMeta: (timeText, hhmm) => `Hu\u00e9spedes entran ${{esAtPrep(hhmm)}} ${{timeText}}`,
      dueTodayMeta: (timeText, hhmm) => `Hu\u00e9spedes entran hoy ${{esAtPrep(hhmm)}} ${{timeText}}`,
      cleanByMeta: (dateText, timeText, hhmm) => `Limpiar antes del ${{dateText}} ${{esAtPrep(hhmm)}} ${{timeText}}`,
      cleanedMeta: "Limpio y Listo",
      cleanedBeforeMeta: (dateText, timeText, hhmm) => `Limpio \u00b7 Entrada ${{dateText}} ${{esAtPrep(hhmm)}} ${{timeText}}`,
      lateCheckOutBadge: (timeText) => `SALIDA TARDE (${{timeText.toUpperCase()}})`,
      earlyCheckOutBadge: (timeText) => `SALIDA TEMPRANO (${{timeText.toUpperCase()}})`,
      earlyCheckInBadge: (timeText) => `ENTRADA TEMPRANO (${{timeText.toUpperCase()}})`,
      lateCheckInBadge: (timeText) => `ENTRADA TARDE (${{timeText.toUpperCase()}})`,
      markCleanedBtn: "Marcar Limpio \u2713",
      undoCleanedBtn: "Deshacer",
      savingBtn: "Guardando...",
      toastCleaned: "Marcado como LIMPIO. Todos ver\u00e1n el cambio en ~30 segundos.",
      toastUndone: "Revertido a Listo para Limpiar. Todos ver\u00e1n el cambio en ~30 segundos.",
      dayWindowBadge: (n) => `VENTANA DE ${{n}} ${{n === 1 ? "D\u00cdA" : "D\u00cdAS"}}`,
      checkOutLabel: "Salida:",
      checkInLabel: "Entrada:",
      atTimeFor: (hhmm) => esAtPrep(hhmm),
      daysAvailableMeta: (n) => `${{n}} ${{n === 1 ? "d\u00eda disponible" : "d\u00edas disponibles"}} para limpiar`,
      openWindowBadge: "VENTANA ABIERTA",
      openAfterward: "Calendario abierto despu\u00e9s",
      flexibleClean: "Limpieza flexible",
      holidaysHeading: (monthName) => `Feriados de ${{monthName}}`,
      holidayItemDate: (monthName, day) => `${{day}} de ${{monthName}}`,
      formatShortDate: (dow, m, d, t) => `${{t.weekdays[dow]}}, ${{d}} ${{t.monthsShort[m]}}`,
      holidays: {{
        "New Year's Day": "A\u00f1o Nuevo",
        "MLK Jr. Day": "D\u00eda de MLK Jr.",
        "Presidents' Day": "D\u00eda de los Presidentes",
        "Memorial Day": "D\u00eda de los Ca\u00eddos",
        "Juneteenth": "Juneteenth",
        "4th of July": "4 de Julio",
        "Labor Day": "D\u00eda del Trabajo",
        "Columbus Day": "D\u00eda de la Raza",
        "Veterans Day": "D\u00eda de los Veteranos",
        "Thanksgiving": "D\u00eda de Acci\u00f3n de Gracias",
        "Christmas Day": "Navidad"
      }}
    }}
  }};

  function detectInitialLanguage() {{
    try {{
      const params = new URLSearchParams(window.location.search);
      const q = (params.get("lang") || "").toLowerCase();
      if (q === "es" || q === "en") return q;
    }} catch (e) {{}}
    try {{
      const saved = localStorage.getItem(LANG_STORAGE_KEY);
      if (saved === "es" || saved === "en") return saved;
    }} catch (e) {{}}
    const navLangs = (navigator.languages && navigator.languages.length) ? navigator.languages : [navigator.language || "en"];
    for (const l of navLangs) {{
      if (typeof l === "string" && l.toLowerCase().startsWith("es")) return "es";
    }}
    return "en";
  }}

  let currentLang = detectInitialLanguage();

  const now = new Date();
  const minYear = now.getFullYear(), minMonth = now.getMonth();
  let current = new Date(minYear, minMonth, 1);

  function parseLocal(dateStr) {{
    const [y, m, d] = dateStr.split('-').map(Number);
    return new Date(y, m - 1, d);
  }}
  function formatShortDate(dateStr) {{
    const dt = parseLocal(dateStr);
    const t = I18N[currentLang];
    return t.formatShortDate(dt.getDay(), dt.getMonth(), dt.getDate(), t);
  }}
  function translateHoliday(name) {{
    const map = I18N[currentLang].holidays;
    return (map && map[name]) ? map[name] : name;
  }}
  function setLanguage(lang) {{
    if (lang !== "en" && lang !== "es") return;
    currentLang = lang;
    try {{ localStorage.setItem(LANG_STORAGE_KEY, lang); }} catch (e) {{}}
    applyLanguage();
  }}
  function applyLanguage() {{
    const t = I18N[currentLang];
    document.documentElement.lang = currentLang;
    document.title = t.docTitle;
    document.getElementById("bannerTitle").innerText = t.bannerTitle;
    document.getElementById("bannerSub").innerText = t.bannerSub;
    document.getElementById("windowsTitle").innerText = t.windowsTitle;
    document.getElementById("prevBtn").innerText = t.prevBtn;
    document.getElementById("todayBtn").innerText = t.todayBtn;
    document.getElementById("nextBtn").innerText = t.nextBtn;
    document.getElementById("legendOpen").innerText = t.legendOpen;
    document.getElementById("legendBooked").innerText = t.legendBooked;
    document.getElementById("legendTurnover").innerText = t.legendTurnover;
    document.getElementById("legendHoliday").innerText = t.legendHoliday;
    document.getElementById("updatedLabel").innerText = updatedText[currentLang] || updatedText.en;
    document.getElementById("weekdaysRow").innerHTML = t.weekdays.map(w => `<div>${{w}}</div>`).join("");

    const enBtn = document.getElementById("langBtnEn");
    const esBtn = document.getElementById("langBtnEs");
    enBtn.classList.toggle("active", currentLang === "en");
    esBtn.classList.toggle("active", currentLang === "es");
    enBtn.setAttribute("aria-pressed", currentLang === "en" ? "true" : "false");
    esBtn.setAttribute("aria-pressed", currentLang === "es" ? "true" : "false");

    renderWindowsList();
    renderCalendar();
  }}
  function getAdminPat() {{
    try {{ return localStorage.getItem("mc_admin_pat") || ""; }} catch (e) {{ return ""; }}
  }}
  function isAdminMode() {{
    try {{ return (window.self === window.top) && Boolean(getAdminPat()); }} catch (e) {{ return false; }}
  }}
  function showCleanToast(msg, isError) {{
    const el = document.getElementById("cleanToast");
    if (!el) return;
    el.className = "clean-toast " + (isError ? "err" : "ok");
    el.innerText = msg;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {{ el.className = "clean-toast"; }}, 6000);
  }}
  async function loadCleaningStatus() {{
    const pat = isAdminMode() ? getAdminPat() : "";
    try {{
      if (pat) {{
        const url = `https://api.github.com/repos/${{GITHUB_OWNER}}/${{GITHUB_REPO}}/contents/${{CLEANING_STATUS_PATH}}?t=${{Date.now()}}`;
        const res = await fetch(url, {{
          headers: {{ "Authorization": `Bearer ${{pat}}`, "Accept": "application/vnd.github+json" }}
        }});
        if (res.status === 404) {{
          cleaningStatus = {{}};
          cleaningStatusSha = null;
          renderWindowsList();
          return;
        }}
        if (res.ok) {{
          const data = await res.json();
          cleaningStatusSha = data.sha;
          const decoded = atob(data.content.replace(/\\n/g, ""));
          const parsed = JSON.parse(decoded || "{{}}");
          if (parsed && typeof parsed === "object") cleaningStatus = parsed;
          renderWindowsList();
        }}
      }} else {{
        const res = await fetch(`${{CLEANING_STATUS_PUBLIC_URL}}?t=${{Date.now()}}`);
        if (res.ok) {{
          const parsed = await res.json();
          if (parsed && typeof parsed === "object") {{
            cleaningStatus = parsed;
            renderWindowsList();
          }}
        }}
      }}
    }} catch (e) {{}}
  }}
  async function toggleCleaned(checkoutDate, btnEl) {{
    if (!isAdminMode()) return;
    const pat = getAdminPat();
    const t = I18N[currentLang];
    if (btnEl) {{ btnEl.disabled = true; btnEl.innerText = t.savingBtn; }}
    try {{
      // Fetch latest file SHA first to prevent multi-device conflicts
      const getUrl = `https://api.github.com/repos/${{GITHUB_OWNER}}/${{GITHUB_REPO}}/contents/${{CLEANING_STATUS_PATH}}?t=${{Date.now()}}`;
      const getRes = await fetch(getUrl, {{
        headers: {{ "Authorization": `Bearer ${{pat}}`, "Accept": "application/vnd.github+json" }}
      }});
      let latestStatus = Object.assign({{}}, cleaningStatus);
      let latestSha = cleaningStatusSha;
      if (getRes.status === 404) {{
        latestStatus = {{}};
        latestSha = null;
      }} else if (getRes.ok) {{
        const data = await getRes.json();
        latestSha = data.sha;
        const decoded = atob(data.content.replace(/\\n/g, ""));
        latestStatus = JSON.parse(decoded || "{{}}") || {{}};
      }} else {{
        throw new Error(`GitHub API error (${{getRes.status}}). Sign in again via Admin.`);
      }}

      const wasCleaned = Boolean(latestStatus[checkoutDate] && latestStatus[checkoutDate].cleaned);
      if (wasCleaned) {{
        delete latestStatus[checkoutDate];
      }} else {{
        latestStatus[checkoutDate] = {{ cleaned: true, updated_at: new Date().toISOString() }};
      }}

      // Prune entries older than 60 days to keep cleaning_status.json compact
      const cutoff = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 60);
      const cutoffStr = `${{cutoff.getFullYear()}}-${{String(cutoff.getMonth() + 1).padStart(2, '0')}}-${{String(cutoff.getDate()).padStart(2, '0')}}`;
      Object.keys(latestStatus).forEach(k => {{ if (k < cutoffStr) delete latestStatus[k]; }});

      const jsonStr = JSON.stringify(latestStatus, null, 2) + "\\n";
      const base64Content = btoa(unescape(encodeURIComponent(jsonStr)));
      const payload = {{
        message: wasCleaned ? `Undo cleaned status for ${{checkoutDate}}` : `Mark ${{checkoutDate}} turnover as cleaned`,
        content: base64Content
      }};
      if (latestSha) payload.sha = latestSha;

      const putUrl = `https://api.github.com/repos/${{GITHUB_OWNER}}/${{GITHUB_REPO}}/contents/${{CLEANING_STATUS_PATH}}`;
      const putRes = await fetch(putUrl, {{
        method: "PUT",
        headers: {{
          "Authorization": `Bearer ${{pat}}`,
          "Accept": "application/vnd.github+json",
          "Content-Type": "application/json"
        }},
        body: JSON.stringify(payload)
      }});
      if (!putRes.ok) {{
        const errData = await putRes.json().catch(() => ({{}}));
        throw new Error(errData.message || `Failed to save status (${{putRes.status}})`);
      }}
      const result = await putRes.json();
      cleaningStatusSha = result.content.sha;
      cleaningStatus = latestStatus;
      renderWindowsList();
      showCleanToast(wasCleaned ? t.toastUndone : t.toastCleaned, false);
    }} catch (err) {{
      showCleanToast("Error: " + err.message, true);
      renderWindowsList();
    }}
  }}
  function esAtPrep(hhmm) {{
    const hh = parseInt(String(hhmm || "16:00").split(":")[0], 10);
    return (hh === 1 || hh === 13) ? "a la" : "a las";
  }}
  function formatCleanTime(hhmm, fallback) {{
    const val = String(hhmm || fallback || "10:00");
    const parts = val.split(":");
    const h24 = parseInt(parts[0], 10);
    const mm = parseInt(parts[1] || "0", 10);
    if (isNaN(h24)) return fallback || "10 am";
    const suffix = h24 >= 12 ? "pm" : "am";
    const h12 = (h24 % 12) === 0 ? 12 : (h24 % 12);
    return mm === 0 ? `${{h12}} ${{suffix}}` : `${{h12}}:${{String(mm).padStart(2, "0")}} ${{suffix}}`;
  }}
  function formatTimeHtml(hhmm, defaultHhmm) {{
    const txt = formatCleanTime(hhmm, defaultHhmm);
    const isCustom = Boolean(hhmm && hhmm !== defaultHhmm);
    return isCustom ? `<span class="time-mod-pill">${{txt}}</span>` : txt;
  }}
  function buildTimeAlertBadges(w, t) {{
    const badges = [];
    const coHhmm = w.checkout_time || "10:00";
    if (coHhmm > "10:00") {{
      badges.push(`<span class="win-badge time-alert">${{t.lateCheckOutBadge(formatCleanTime(coHhmm, "10:00"))}}</span>`);
    }} else if (coHhmm < "10:00") {{
      badges.push(`<span class="win-badge time-alert">${{t.earlyCheckOutBadge(formatCleanTime(coHhmm, "10:00"))}}</span>`);
    }}
    if (w.next_checkin_date) {{
      const ciHhmm = w.next_checkin_time || "16:00";
      if (ciHhmm < "16:00") {{
        badges.push(`<span class="win-badge time-alert">${{t.earlyCheckInBadge(formatCleanTime(ciHhmm, "16:00"))}}</span>`);
      }} else if (ciHhmm > "16:00") {{
        badges.push(`<span class="win-badge time-alert">${{t.lateCheckInBadge(formatCleanTime(ciHhmm, "16:00"))}}</span>`);
      }}
    }}
    return badges.join("");
  }}
  function renderWindowsList() {{
    const t = I18N[currentLang];
    const container = document.getElementById("windowsList");
    const todayStr = `${{now.getFullYear()}}-${{String(now.getMonth() + 1).padStart(2, '0')}}-${{String(now.getDate()).padStart(2, '0')}}`;
    const adminOn = isAdminMode();
    const activeWindows = (upcomingWindows || []).filter(w => {{
      if (w.type === "SAME_DAY") return w.checkout_date >= todayStr;
      if (w.type === "WINDOW") return w.next_checkin_date >= todayStr;
      return true;
    }});
    if (activeWindows.length === 0) {{
      container.innerHTML = `<div class="window-row"><div class="win-details">${{t.noCheckouts}}</div></div>`;
      return;
    }}
    container.innerHTML = activeWindows.map(w => {{
      const isCleaned = Boolean(cleaningStatus && cleaningStatus[w.checkout_date] && cleaningStatus[w.checkout_date].cleaned);
      const canToggle = adminOn && (w.checkout_date <= todayStr || isCleaned);
      const actionBtn = canToggle
        ? `<button type="button" class="win-action-btn${{isCleaned ? " undo" : ""}}" onclick="toggleCleaned('${{w.checkout_date}}', this)">${{isCleaned ? t.undoCleanedBtn : t.markCleanedBtn}}</button>`
        : "";
      const coHhmm = w.checkout_time || "10:00";
      const ciHhmm = w.next_checkin_time || "16:00";
      const coTimeHtml = formatTimeHtml(coHhmm, "10:00");
      const ciTimeHtml = formatTimeHtml(ciHhmm, "16:00");
      const ciTimeText = formatCleanTime(ciHhmm, "16:00");
      const timeAlertsHtml = isCleaned ? "" : buildTimeAlertBadges(w, t);
      const sameDayRangeHtml = (coHhmm !== "10:00" || ciHhmm !== "16:00")
        ? `${{coTimeHtml}} &ndash; ${{ciTimeHtml}}`
        : `<strong>${{formatCleanTime(coHhmm, "10:00")}} &ndash; ${{ciTimeText}}</strong>`;

      if (isCleaned) {{
        const detailsHtml = w.type === "SAME_DAY"
          ? `<strong>${{formatShortDate(w.checkout_date)}}</strong> &mdash; ${{t.sameDayClean}} ${{sameDayRangeHtml}}`
          : (w.type === "WINDOW"
            ? `<strong>${{t.checkOutLabel}}</strong> ${{formatShortDate(w.checkout_date)}} ${{t.atTimeFor(coHhmm)}} ${{coTimeHtml}} &rarr; <strong>${{t.checkInLabel}}</strong> ${{formatShortDate(w.next_checkin_date)}} ${{t.atTimeFor(ciHhmm)}} ${{ciTimeHtml}}`
            : `<strong>${{t.checkOutLabel}}</strong> ${{formatShortDate(w.checkout_date)}} ${{t.atTimeFor(coHhmm)}} ${{coTimeHtml}} &rarr; ${{t.openAfterward}}`);
        const metaHtml = w.next_checkin_date ? t.cleanedBeforeMeta(formatShortDate(w.next_checkin_date), ciTimeText, ciHhmm) : t.cleanedMeta;
        return `<div class="window-row cleaned"><span class="win-badge cleaned">${{t.cleanedBadge}}</span><div class="win-details">${{detailsHtml}}</div><div class="win-right"><span class="win-meta">${{metaHtml}}</span>${{actionBtn}}</div></div>`;
      }}

      if (w.type === "SAME_DAY") {{
        const badge = (w.checkout_date === todayStr) ? t.sameDayTodayBadge : t.sameDayBadge;
        const meta = (w.checkout_date === todayStr) ? t.dueTodayMeta(ciTimeText, ciHhmm) : t.sameDayMeta(ciTimeText, ciHhmm);
        return `<div class="window-row urgent"><div class="win-badges"><span class="win-badge urgent">${{badge}}</span>${{timeAlertsHtml}}</div><div class="win-details"><strong>${{formatShortDate(w.checkout_date)}}</strong> &mdash; ${{t.sameDayClean}} ${{sameDayRangeHtml}}</div><div class="win-right"><span class="win-meta">${{meta}}</span>${{actionBtn}}</div></div>`;
      }} else if (w.type === "WINDOW") {{
        if (w.next_checkin_date === todayStr) {{
          return `<div class="window-row urgent"><div class="win-badges"><span class="win-badge urgent">${{t.dueTodayBadge}}</span>${{timeAlertsHtml}}</div><div class="win-details"><strong>${{t.checkOutLabel}}</strong> ${{formatShortDate(w.checkout_date)}} ${{t.atTimeFor(coHhmm)}} ${{coTimeHtml}} &rarr; <strong>${{t.checkInLabel}}</strong> ${{formatShortDate(w.next_checkin_date)}} ${{t.atTimeFor(ciHhmm)}} ${{ciTimeHtml}}</div><div class="win-right"><span class="win-meta">${{t.dueTodayMeta(ciTimeText, ciHhmm)}}</span>${{actionBtn}}</div></div>`;
        }} else if (w.checkout_date <= todayStr && todayStr < w.next_checkin_date) {{
          return `<div class="window-row ready"><div class="win-badges"><span class="win-badge ready">${{t.readyToCleanBadge}}</span>${{timeAlertsHtml}}</div><div class="win-details"><strong>${{t.checkOutLabel}}</strong> ${{formatShortDate(w.checkout_date)}} ${{t.atTimeFor(coHhmm)}} ${{coTimeHtml}} &rarr; <strong>${{t.checkInLabel}}</strong> ${{formatShortDate(w.next_checkin_date)}} ${{t.atTimeFor(ciHhmm)}} ${{ciTimeHtml}}</div><div class="win-right"><span class="win-meta">${{t.cleanByMeta(formatShortDate(w.next_checkin_date), ciTimeText, ciHhmm)}}</span>${{actionBtn}}</div></div>`;
        }}
        return `<div class="window-row"><div class="win-badges"><span class="win-badge normal">${{t.dayWindowBadge(w.gap_days)}}</span>${{timeAlertsHtml}}</div><div class="win-details"><strong>${{t.checkOutLabel}}</strong> ${{formatShortDate(w.checkout_date)}} ${{t.atTimeFor(coHhmm)}} ${{coTimeHtml}} &rarr; <strong>${{t.checkInLabel}}</strong> ${{formatShortDate(w.next_checkin_date)}} ${{t.atTimeFor(ciHhmm)}} ${{ciTimeHtml}}</div><div class="win-right"><span class="win-meta">${{t.daysAvailableMeta(w.gap_days)}}</span>${{actionBtn}}</div></div>`;
      }} else {{
        const isReady = w.checkout_date <= todayStr;
        const rowCls = isReady ? "window-row ready" : "window-row";
        const badgeCls = isReady ? "win-badge ready" : "win-badge normal";
        const badgeTxt = isReady ? t.readyToCleanBadge : t.openWindowBadge;
        return `<div class="${{rowCls}}"><div class="win-badges"><span class="${{badgeCls}}">${{badgeTxt}}</span>${{timeAlertsHtml}}</div><div class="win-details"><strong>${{t.checkOutLabel}}</strong> ${{formatShortDate(w.checkout_date)}} ${{t.atTimeFor(coHhmm)}} ${{coTimeHtml}} &rarr; ${{t.openAfterward}}</div><div class="win-right"><span class="win-meta">${{t.flexibleClean}}</span>${{actionBtn}}</div></div>`;
      }}
    }}).join("");
  }}
  function renderCalendar() {{
    const t = I18N[currentLang];
    const year = current.getFullYear(), month = current.getMonth();
    const monthNames = t.months;
    document.getElementById("monthLabel").innerText = monthNames[month] + " " + year;
    document.getElementById("prevBtn").style.display = (year < minYear || (year === minYear && month <= minMonth)) ? "none" : "inline-block";

    const firstDay = new Date(year, month, 1).getDay();
    const daysInMonth = new Date(year, month + 1, 0).getDate();
    const grid = document.getElementById("daysGrid");
    grid.innerHTML = "";
    let currentMonthHolidays = [];

    for (let i = 0; i < firstDay; i++) {{
      const empty = document.createElement("div");
      empty.className = "day-cell empty";
      grid.appendChild(empty);
    }}

    for (let d = 1; d <= daysInMonth; d++) {{
      const cell = document.createElement("div");
      const dateStr = `${{year}}-${{String(month + 1).padStart(2, '0')}}-${{String(d).padStart(2, '0')}}`;
      const info = dataMap[dateStr];
      const rawHoliday = (info && info.holiday) ? info.holiday : (holidayCatalog[dateStr] || "");
      const holidayName = rawHoliday ? translateHoliday(rawHoliday) : "";
      let starHtml = "";
      if (holidayName) {{
        starHtml = `<span class="holiday-star" title="${{holidayName}}">★</span>`;
        currentMonthHolidays.push({{ day: d, name: holidayName }});
      }}
      if (!info) {{
        cell.className = "day-cell empty";
      }} else {{
        cell.className = "day-cell";
        if (info.state === "SAME_DAY_TURNOVER") cell.classList.add("state-turnover");
        else if (info.state === "CHECK_IN_FROM_PAST") cell.classList.add("state-checkin-past");
        else if (info.state === "CHECK_IN") cell.classList.add("state-checkin");
        else if (info.state === "CHECK_OUT") cell.classList.add("state-checkout");
        else if (info.state === "BOOKED") cell.classList.add("state-booked");
        else cell.classList.add("state-open");
      }}
      cell.innerHTML = `<div class="day-top">${{starHtml}}<span class="day-num">${{d}}</span></div>`;
      grid.appendChild(cell);
    }}

    const trailingEmpty = (7 - ((firstDay + daysInMonth) % 7)) % 7;
    for (let i = 0; i < trailingEmpty; i++) {{
      const empty = document.createElement("div");
      empty.className = "day-cell empty";
      grid.appendChild(empty);
    }}

    const holidayContainer = document.getElementById("monthlyHolidays");
    if (currentMonthHolidays.length > 0) {{
      holidayContainer.innerHTML = `<div class="holiday-list-title">${{t.holidaysHeading(monthNames[month])}}</div><ul class="holiday-list">${{currentMonthHolidays.map(h => `<li class="holiday-item"><span style="color:var(--star-color);">★</span> ${{t.holidayItemDate(monthNames[month], h.day)}}: ${{h.name}}</li>`).join("")}}</ul>`;
      holidayContainer.style.display = "block";
    }} else {{
      holidayContainer.style.display = "none";
    }}
  }}
  function changeMonth(delta) {{
    const nextDate = new Date(current.getFullYear(), current.getMonth() + delta, 1);
    if (nextDate.getFullYear() < minYear || (nextDate.getFullYear() === minYear && nextDate.getMonth() < minMonth)) return;
    current = nextDate;
    renderCalendar();
  }}
  function goToday() {{ current = new Date(minYear, minMonth, 1); renderCalendar(); }}
  function signOut() {{
    try {{
      localStorage.removeItem("mc_admin_user");
      localStorage.removeItem("mc_admin_pass");
      localStorage.removeItem("mc_admin_pat");
    }} catch (e) {{}}
    window.location.href = "direct_reservations.html";
  }}
  try {{
    const isStandalone = (window.self === window.top);
    const fromAdmin = (new URLSearchParams(window.location.search).get("from") === "admin");
    if (isStandalone || fromAdmin) {{
      document.getElementById("adminNavBar").style.display = "flex";
      document.body.classList.add("standalone-mode");
    }}
  }} catch (e) {{}}
  applyLanguage();
  loadCleaningStatus();
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# 5. Reservations Overview Dashboard Builder (reservations.html)
# ---------------------------------------------------------------------------
class AllBookingsCalendarBuilder:
    def __init__(self, title: str = "Reservations | Mammoth Charm"):
        self.title = title

    def _normalize_stays(self, event_blocks: List[Dict[str, str]]) -> List[Dict[str, Any]]:
        stays: List[Dict[str, Any]] = []
        for b in event_blocks:
            s_str = b.get("start", "")
            e_str = b.get("end", "")
            try:
                s_date = datetime.strptime(s_str, "%Y-%m-%d").date()
                e_date = datetime.strptime(e_str, "%Y-%m-%d").date()
                if e_date <= s_date:
                    continue
            except ValueError:
                continue

            raw_type = (b.get("type") or "").strip()
            raw_label = (b.get("label") or "").strip()
            low_type = raw_type.lower()
            low_label = raw_label.lower()

            if low_type in ("owner", "owner stay") or "owner" in low_label:
                category = "owner"
                type_label = "Owner"
                label = "Owner Reservation"
            elif low_type in ("direct", "direct booking", "direct reservation", "guest stay"):
                category = "direct"
                type_label = "Direct"
                label = "Direct Reservation"
            elif low_type == "vrbo" or "vrbo" in low_label:
                category = "vrbo"
                type_label = "Vrbo"
                label = "Vrbo Reservation"
            else:
                category = "airbnb"
                type_label = "Airbnb"
                label = "Airbnb Reservation"

            stays.append({
                "res_key": b.get("res_key", ""),
                "start": s_str,
                "end": e_str,
                "orig_start": b.get("orig_start", s_str),
                "orig_end": b.get("orig_end", e_str),
                "checkin_time": b.get("checkin_time", DEFAULT_CHECKIN_TIME),
                "checkout_time": b.get("checkout_time", DEFAULT_CHECKOUT_TIME),
                "nights": (e_date - s_date).days,
                "label": label,
                "category": category,
                "typeLabel": type_label,
                "code": b.get("code", ""),
                "url": b.get("url", ""),
                "modified": bool(b.get("modified", False))
            })

        stays.sort(key=lambda x: (x["start"], x["end"]))
        return stays

    def build_html(self, event_blocks: List[Dict[str, str]]) -> str:
        stays = self._normalize_stays(event_blocks)
        stays_json = json.dumps(stays)
        now_local = datetime.now(ZoneInfo(TIMEZONE_STR)) if ZoneInfo else datetime.utcnow() - timedelta(hours=7)
        updated_str = f"{now_local.strftime('%b %d, %Y')} at {now_local.strftime('%I:%M %p').lstrip('0').lower()}"

        holiday_map = {}
        for y in range(now_local.year - 1, now_local.year + 3):
            holiday_map.update(calculate_us_holidays(y))
        holidays_json = json.dumps(holiday_map)

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="robots" content="noindex, nofollow">
<title>{self.title}</title>
<style>
  :root {{
    --slate-900: #0f172a; --slate-800: #1e293b; --slate-700: #334155;
    --slate-500: #64748b; --slate-200: #e2e8f0; --slate-100: #f1f5f9; --slate-50: #f8fafc;
    --cyan-500: #00c4b3; --cyan-600: #00a89a;
    --bg-open: #dcfce7; --border-open: #86efac; --text-open: #166534;
    --bg-owner: #dbeafe; --border-owner: #93c5fd; --text-owner: #1d4ed8;
    --bg-direct: #ede9fe; --border-direct: #c4b5fd; --text-direct: #6d28d9;
    --bg-airbnb: #ffe4e6; --border-airbnb: #fda4af; --text-airbnb: #be123c;
    --bg-vrbo: #fef3c7; --border-vrbo: #fcd34d; --text-vrbo: #b45309;
    --bg-muted: #e2e8f0; --text-muted: #64748b;
    --grid-line: #cbd5e1; --bg-past: #f8fafc; --star-color: #0f172a;
  }}
  * {{ box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
  body {{ margin: 0; padding: 0; background: var(--slate-100); color: var(--slate-800); min-height: 100vh; overflow-x: hidden; }}

  .admin-header {{ background: var(--slate-900); color: #fff; padding: 16px 24px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; }}
  .brand-title {{ font-size: 1.25rem; font-weight: 900; letter-spacing: 0.05em; text-transform: uppercase; display: flex; align-items: center; gap: 10px; line-height: 1.2; }}
  .header-actions {{ display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }}
  .btn-outline {{ background: transparent; border: 1px solid #475569; color: #cbd5e1; padding: 7px 13px; border-radius: 6px; font-size: 0.82rem; font-weight: 700; cursor: pointer; text-decoration: none; white-space: nowrap; line-height: 1.2; font-family: inherit; }}
  .btn-outline:hover {{ border-color: var(--cyan-500); color: var(--cyan-500); }}
  .btn-outline.active {{ border-color: var(--cyan-500); color: var(--cyan-500); background: rgba(0, 196, 179, 0.12); }}

  .dashboard-wrap {{ width: 100%; max-width: 960px; margin: 0 auto 48px; padding: 0 14px; display: flex; flex-direction: column; gap: 18px; }}
  .page-banner {{ text-align: center; padding: 20px 12px 2px; }}
  .page-banner-title {{ font-size: 1.85rem; font-weight: 900; color: var(--cyan-600); text-transform: uppercase; letter-spacing: 0.03em; margin: 0 0 4px; }}
  .page-banner-sub {{ font-size: 0.96rem; color: #475569; font-weight: 600; margin: 0; }}

  .summary-card {{ border: 1px solid #cbd5e1; border-radius: 6px; background: #ffffff; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.05); }}
  .summary-header {{ background: var(--slate-900); color: #ffffff; padding: 12px 18px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; }}
  .summary-title {{ font-size: 1.05rem; font-weight: 800; margin: 0; letter-spacing: 0.02em; text-transform: uppercase; }}
  .summary-totals {{ background: rgba(0, 196, 179, 0.16); color: #5eead4; border: 1px solid rgba(0, 196, 179, 0.4); font-size: 0.78rem; font-weight: 800; padding: 4px 10px; border-radius: 999px; white-space: nowrap; }}

  .filter-bar {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; padding: 12px 16px; background: var(--slate-50); border-bottom: 1px solid var(--slate-200); }}
  .filter-pills {{ display: flex; gap: 7px; flex-wrap: wrap; align-items: center; }}
  .filter-pill {{ border: 1px solid #cbd5e1; background: #ffffff; color: var(--slate-700); padding: 6px 12px; border-radius: 999px; font-size: 0.78rem; font-weight: 800; cursor: pointer; transition: all 0.15s; white-space: nowrap; }}
  .filter-pill:hover {{ border-color: var(--slate-900); color: var(--slate-900); }}
  .filter-pill.active[data-filter="all"] {{ background: var(--slate-900); border-color: var(--slate-900); color: #ffffff; }}
  .filter-pill.active[data-filter="owner"] {{ background: var(--text-owner); border-color: var(--text-owner); color: #ffffff; }}
  .filter-pill.active[data-filter="direct"] {{ background: var(--text-direct); border-color: var(--text-direct); color: #ffffff; }}
  .filter-pill.active[data-filter="airbnb"] {{ background: var(--text-airbnb); border-color: var(--text-airbnb); color: #ffffff; }}
  .filter-pill.active[data-filter="vrbo"] {{ background: var(--text-vrbo); border-color: var(--text-vrbo); color: #ffffff; }}
  .filter-pill.active[data-filter="modified"] {{ background: #d97706; border-color: #d97706; color: #ffffff; }}

  .past-toggle {{ display: inline-flex; align-items: center; gap: 7px; font-size: 0.8rem; font-weight: 700; color: var(--slate-700); cursor: pointer; user-select: none; }}
  .past-toggle input {{ width: 15px; height: 15px; accent-color: var(--cyan-600); cursor: pointer; }}

  .stays-list {{ padding: 12px 16px; display: flex; flex-direction: column; gap: 8px; max-height: 420px; overflow-y: auto; }}
  .stay-row {{ display: flex; justify-content: space-between; align-items: center; padding: 10px 12px; border-radius: 6px; border: 1px solid var(--slate-200); background: var(--slate-50); gap: 10px; flex-wrap: wrap; cursor: pointer; transition: border-color 0.15s, background 0.15s; }}
  .stay-row:hover {{ border-color: var(--cyan-600); background: #ffffff; }}
  .stay-row.past {{ opacity: 0.72; }}
  .stay-left {{ display: flex; align-items: center; gap: 10px; flex: 1; min-width: 220px; flex-wrap: wrap; }}
  .cat-badge {{ font-size: 0.7rem; font-weight: 800; padding: 4px 8px; border-radius: 4px; text-transform: uppercase; white-space: nowrap; }}
  .cat-badge.owner {{ background: var(--bg-owner); color: var(--text-owner); border: 1px solid var(--border-owner); }}
  .cat-badge.direct {{ background: var(--bg-direct); color: var(--text-direct); border: 1px solid var(--border-direct); }}
  .cat-badge.airbnb {{ background: var(--bg-airbnb); color: var(--text-airbnb); border: 1px solid var(--border-airbnb); }}
  .cat-badge.vrbo {{ background: var(--bg-vrbo); color: var(--text-vrbo); border: 1px solid var(--border-vrbo); }}
  .status-chip {{ font-size: 0.66rem; font-weight: 800; padding: 2px 6px; border-radius: 4px; text-transform: uppercase; white-space: nowrap; }}
  .status-chip.live {{ background: #16a34a; color: #ffffff; }}
  .status-chip.past {{ background: #e2e8f0; color: #475569; }}
  .res-code-link {{ font-size: 0.7rem; font-weight: 800; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; padding: 2px 7px; border-radius: 4px; background: #ffffff; color: #0f766e; border: 1px solid #99f6e4; text-decoration: none; white-space: nowrap; }}
  .res-code-link:hover {{ background: #0f766e; color: #ffffff; border-color: #0f766e; }}
  .res-code-pill {{ font-size: 0.7rem; font-weight: 800; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; padding: 2px 7px; border-radius: 4px; background: #ffffff; color: #475569; border: 1px solid #cbd5e1; white-space: nowrap; }}
  .mod-pill-link {{ font-size: 0.66rem; font-weight: 800; padding: 2px 7px; border-radius: 4px; text-transform: uppercase; white-space: nowrap; background: #fef3c7; color: #b45309; border: 1px solid #f59e0b; text-decoration: none; letter-spacing: 0.02em; transition: all 0.15s; }}
  .mod-pill-link:hover {{ background: #f59e0b; color: #ffffff; border-color: #d97706; }}
  .auth-lock-card {{ max-width: 460px; margin: 56px auto; background: #ffffff; border: 1px solid var(--slate-200); border-radius: 10px; padding: 28px; text-align: center; box-shadow: 0 4px 14px rgba(15,23,42,0.06); display: none; }}
  .auth-lock-title {{ font-size: 1.25rem; font-weight: 800; color: var(--slate-900); margin: 0 0 8px; }}
  .auth-lock-sub {{ font-size: 0.88rem; color: var(--slate-500); margin: 0 0 20px; line-height: 1.45; }}
  .auth-lock-btn {{ display: inline-block; background: var(--cyan-500); color: var(--slate-900); text-decoration: none; padding: 10px 20px; border-radius: 6px; font-weight: 800; font-size: 0.92rem; }}
  .auth-lock-btn:hover {{ background: var(--cyan-600); }}
  .stay-details {{ display: flex; flex-direction: column; gap: 2px; }}
  .stay-name {{ font-size: 0.9rem; font-weight: 800; color: var(--slate-900); display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }}
  .stay-dates {{ font-size: 0.82rem; font-weight: 600; color: var(--slate-700); }}
  .stay-mod-note {{ font-size: 0.74rem; font-weight: 700; color: #b45309; }}
  .stay-right {{ display: flex; align-items: center; gap: 10px; white-space: nowrap; }}
  .nights-pill {{ font-size: 0.76rem; font-weight: 800; color: var(--slate-700); background: #ffffff; border: 1px solid #cbd5e1; padding: 4px 9px; border-radius: 999px; }}
  .jump-hint {{ font-size: 0.75rem; font-weight: 700; color: var(--cyan-600); }}

  .cal-container {{ width: 100%; border: 1px solid #cbd5e1; border-radius: 6px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.05); background: #ffffff; }}
  .cal-header {{ display: flex; justify-content: space-between; align-items: center; padding: 14px 18px; background: var(--slate-900); color: #ffffff; }}
  .cal-title {{ font-size: 1.35rem; font-weight: 800; margin: 0; color: #ffffff; letter-spacing: -0.01em; }}
  .nav-btns {{ display: flex; gap: 8px; align-items: center; }}
  .nav-btn {{ background: var(--cyan-500); border: none; color: var(--slate-900); padding: 8px 14px; border-radius: 6px; cursor: pointer; font-weight: 700; font-size: 0.88rem; transition: background 0.15s; white-space: nowrap; }}
  .nav-btn:hover {{ background: var(--cyan-600); }}

  .legend {{ display: flex; gap: 10px; padding: 10px 18px; background: var(--slate-50); border-bottom: 1px solid var(--slate-200); align-items: center; justify-content: space-between; flex-wrap: wrap; }}
  .legend-items {{ display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }}
  .legend-pill {{ display: inline-flex; align-items: center; padding: 4px 9px; border-radius: 4px; font-size: 0.76rem; font-weight: 700; }}
  .pill-open {{ background: var(--bg-open); color: var(--text-open); border: 1px solid var(--border-open); }}
  .pill-owner {{ background: var(--bg-owner); color: var(--text-owner); border: 1px solid var(--border-owner); }}
  .pill-direct {{ background: var(--bg-direct); color: var(--text-direct); border: 1px solid var(--border-direct); }}
  .pill-airbnb {{ background: var(--bg-airbnb); color: var(--text-airbnb); border: 1px solid var(--border-airbnb); }}
  .pill-vrbo {{ background: var(--bg-vrbo); color: var(--text-vrbo); border: 1px solid var(--border-vrbo); }}
  .pill-holiday {{ background: transparent; color: var(--star-color); font-weight: 800; font-size: 0.8rem; padding: 0 2px; }}
  .updated-label {{ color: var(--slate-500); font-size: 0.74rem; font-weight: 500; }}

  .weekdays {{ display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); background: var(--slate-100); border-bottom: 1px solid var(--slate-200); text-align: center; font-weight: 700; font-size: 0.8rem; padding: 8px 0; color: var(--slate-700); }}
  .days-grid {{ display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 1px; background: var(--grid-line); }}
  .day-cell {{ min-height: 78px; background: #fff; padding: 6px; display: flex; flex-direction: column; justify-content: space-between; user-select: none; min-width: 0; overflow: hidden; }}
  .day-cell.empty {{ background: var(--bg-past); }}
  .day-cell.is-past {{ opacity: 0.72; }}
  .day-top {{ display: flex; justify-content: space-between; align-items: flex-start; width: 100%; min-height: 18px; }}
  .holiday-star {{ font-size: 0.95rem; color: var(--star-color); line-height: 1; }}
  .day-num {{ font-size: 0.84rem; font-weight: 700; text-align: right; color: var(--slate-700); margin-left: auto; line-height: 1; padding: 2px 5px; border-radius: 999px; }}
  .day-num.today {{ background: var(--slate-900); color: var(--cyan-500); font-weight: 900; }}
  .day-tag {{ font-size: 0.66rem; font-weight: 800; padding: 2px 5px; border-radius: 3px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 100%; background: rgba(255,255,255,0.82); color: var(--slate-900); border: 1px solid rgba(15,23,42,0.12); }}
  .day-tag.muted {{ color: var(--text-muted); background: rgba(255,255,255,0.65); }}

  .monthly-holidays {{ background: var(--slate-50); padding: 12px 18px; font-size: 0.85rem; color: var(--slate-700); border-top: 1px solid #cbd5e1; }}
  .holiday-list-title {{ font-weight: 800; margin-bottom: 6px; color: var(--slate-900); text-transform: uppercase; font-size: 0.75rem; letter-spacing: 0.05em; }}
  .holiday-list {{ margin: 0; padding: 0; list-style: none; display: flex; flex-wrap: wrap; gap: 12px 24px; }}
  .holiday-item {{ display: flex; align-items: center; gap: 6px; font-weight: 500; }}

  @media (max-width: 650px) {{
    .admin-header {{ flex-direction: column; align-items: center; justify-content: center; padding: 12px 8px; gap: 10px; }}
    .brand-title {{ font-size: 1.05rem; justify-content: center; text-align: center; }}
    .header-actions {{ width: 100%; justify-content: center; flex-wrap: nowrap; gap: 5px; }}
    .btn-outline {{ padding: 6px 7px; font-size: 0.71rem; flex-shrink: 0; }}
    .page-banner-title {{ font-size: 1.35rem; }}
    .page-banner-sub {{ font-size: 0.84rem; }}
    .summary-header {{ padding: 10px 12px; }}
    .summary-title {{ font-size: 0.92rem; }}
    .filter-bar {{ padding: 10px 12px; }}
    .filter-pill {{ padding: 5px 9px; font-size: 0.72rem; }}
    .stays-list {{ padding: 10px; gap: 6px; }}
    .stay-row {{ padding: 8px 10px; gap: 6px; }}
    .stay-name {{ font-size: 0.84rem; }}
    .stay-dates {{ font-size: 0.76rem; }}
    .jump-hint {{ display: none; }}
    .cal-header {{ padding: 10px 12px; gap: 6px; }}
    .cal-title {{ font-size: 1.05rem; }}
    .nav-btns {{ gap: 4px; }}
    .nav-btn {{ padding: 6px 9px; font-size: 0.74rem; border-radius: 5px; }}
    .legend {{ padding: 8px 10px; gap: 6px; }}
    .legend-items {{ gap: 5px; }}
    .legend-pill {{ padding: 3px 6px; font-size: 0.65rem; }}
    .updated-label {{ font-size: 0.65rem; width: 100%; }}
    .weekdays {{ font-size: 0.68rem; padding: 5px 0; }}
    .day-cell {{ min-height: 54px; padding: 3px 2px; }}
    .holiday-star {{ font-size: 0.72rem; }}
    .day-num {{ font-size: 0.68rem; padding: 1px 4px; }}
    .day-tag {{ font-size: 0.56rem; padding: 1px 3px; }}
    .monthly-holidays {{ padding: 8px 10px; font-size: 0.74rem; }}
    .holiday-list {{ flex-direction: column; gap: 3px; }}
  }}
  @media (max-width: 380px) {{
    .header-actions {{ gap: 3px; }}
    .btn-outline {{ padding: 5px 5px; font-size: 0.64rem; }}
  }}
</style>
</head>
<body>

  <header class="admin-header">
    <div class="brand-title">MAMMOTH CHARM</div>
    <div class="header-actions">
      <a href="direct_reservations.html" class="btn-outline">Admin</a>
      <a href="reservations.html" class="btn-outline active">Reservations</a>
      <a href="pricing.html" class="btn-outline">Pricing</a>
      <a href="calendar_cleaner.html" class="btn-outline">Cleaning</a>
      <button type="button" class="btn-outline" onclick="signOut()">Sign Out</button>
    </div>
  </header>

  <div class="auth-lock-card" id="authLockCard">
    <h1 class="auth-lock-title">Sign In Required</h1>
    <p class="auth-lock-sub">Guest names and reservation details are kept private. Sign in once with your GitHub token on the Admin page to unlock Reservations on this device.</p>
    <a href="direct_reservations.html" class="auth-lock-btn">Go to Admin Sign In</a>
  </div>

  <div class="dashboard-wrap" id="bookingsWrap" style="display: none;">

    <div class="page-banner">
      <h1 class="page-banner-title">RESERVATIONS</h1>
      <p class="page-banner-sub">Owner, Direct, Airbnb &amp; Vrbo Calendar</p>
    </div>

    <div class="summary-card">
      <div class="summary-header">
        <h2 class="summary-title" id="summaryHeading">Upcoming Reservations</h2>
        <span class="summary-totals" id="summaryTotals">0 Reservations &middot; 0 Nights</span>
      </div>
      <div class="filter-bar">
        <div class="filter-pills" role="group" aria-label="Filter reservations by type">
          <button type="button" class="filter-pill active" data-filter="all" aria-pressed="true" onclick="toggleFilter('all')">All</button>
          <button type="button" class="filter-pill" data-filter="owner" aria-pressed="false" onclick="toggleFilter('owner')">Owner</button>
          <button type="button" class="filter-pill" data-filter="direct" aria-pressed="false" onclick="toggleFilter('direct')">Direct</button>
          <button type="button" class="filter-pill" data-filter="airbnb" aria-pressed="false" onclick="toggleFilter('airbnb')">Airbnb</button>
          <button type="button" class="filter-pill" data-filter="vrbo" aria-pressed="false" onclick="toggleFilter('vrbo')">Vrbo</button>
          <button type="button" class="filter-pill" data-filter="modified" aria-pressed="false" onclick="toggleFilter('modified')">Modified</button>
        </div>
        <label class="past-toggle">
          <input type="checkbox" id="showPastToggle" onchange="togglePastStays()">
          Show Past Reservations
        </label>
      </div>
      <div class="stays-list" id="staysList"></div>
    </div>

    <div class="cal-container" id="calendarSection">
      <div class="cal-header">
        <h2 class="cal-title" id="monthLabel">Loading...</h2>
        <div class="nav-btns">
          <button class="nav-btn" onclick="changeMonth(-1)">&#8592; Prev</button>
          <button class="nav-btn" onclick="goToday()">Today</button>
          <button class="nav-btn" onclick="changeMonth(1)">Next &#8594;</button>
        </div>
      </div>
      <div class="legend">
        <div class="legend-items">
          <span class="legend-pill pill-open">Open</span>
          <span class="legend-pill pill-owner">Owner</span>
          <span class="legend-pill pill-direct">Direct</span>
          <span class="legend-pill pill-airbnb">Airbnb</span>
          <span class="legend-pill pill-vrbo">Vrbo</span>
          <span class="pill-holiday">★ US Holiday</span>
        </div>
        <span class="updated-label">Updated: {updated_str}</span>
      </div>
      <div class="weekdays">
        <div>Sun</div><div>Mon</div><div>Tue</div><div>Wed</div><div>Thu</div><div>Fri</div><div>Sat</div>
      </div>
      <div class="days-grid" id="daysGrid"></div>
      <div class="monthly-holidays" id="monthlyHolidays" style="display: none;"></div>
    </div>

  </div>

<script>
  const allStays = {stays_json};
  const holidayCatalog = {holidays_json};
  const GITHUB_OWNER = "davidvargas72";
  const GITHUB_REPO = "mammothcharm";

  const now = new Date();
  const todayStr = `${{now.getFullYear()}}-${{String(now.getMonth() + 1).padStart(2, '0')}}-${{String(now.getDate()).padStart(2, '0')}}`;
  let current = new Date(now.getFullYear(), now.getMonth(), 1);
  const ALL_CATEGORIES = ["owner", "direct", "airbnb", "vrbo"];
  const selectedFilters = new Set(); // source categories; empty = all sources
  let filterModified = false;
  let showPast = false;
  const STD_CHECKIN = "16:00";
  const STD_CHECKOUT = "10:00";

  function getAdminPat() {{
    try {{ return localStorage.getItem("mc_admin_pat") || ""; }} catch (e) {{ return ""; }}
  }}
  async function fetchPrivateJson(path, pat) {{
    try {{
      const res = await fetch(`https://api.github.com/repos/${{GITHUB_OWNER}}/${{GITHUB_REPO}}/contents/${{path}}?t=${{Date.now()}}`, {{
        headers: {{ "Authorization": `Bearer ${{pat}}`, "Accept": "application/vnd.github+json" }}
      }});
      if (!res.ok) return null;
      const data = await res.json();
      const decoded = atob(data.content.replace(/\\n/g, ""));
      return JSON.parse(decoded || "null");
    }} catch (e) {{ return null; }}
  }}
  async function hydratePrivateGuestNames(pat) {{
    const [manualData, otaData, overridesData] = await Promise.all([
      fetchPrivateJson("direct_bookings.json", pat),
      fetchPrivateJson("ota_guests.json", pat),
      fetchPrivateJson("reservation_overrides.json", pat)
    ]);
    let changed = false;
    let datesChanged = false;

    if (overridesData && typeof overridesData === "object") {{
      allStays.forEach(s => {{
        if (!s.res_key) return;
        const ov = overridesData[s.res_key];
        if (ov && ov.new_start && ov.new_end && ov.new_end > ov.new_start) {{
          const origS = ov.orig_start || s.orig_start || s.start;
          const origE = ov.orig_end || s.orig_end || s.end;
          const nextCi = ov.checkin_time || STD_CHECKIN;
          const nextCo = ov.checkout_time || STD_CHECKOUT;
          if (s.start !== ov.new_start || s.end !== ov.new_end || s.checkin_time !== nextCi || s.checkout_time !== nextCo || !s.modified) {{
            if (s.start !== ov.new_start || s.end !== ov.new_end) datesChanged = true;
            s.orig_start = origS;
            s.orig_end = origE;
            s.start = ov.new_start;
            s.end = ov.new_end;
            s.checkin_time = nextCi;
            s.checkout_time = nextCo;
            s.nights = Math.round((parseLocal(s.end) - parseLocal(s.start)) / 86400000);
            s.modified = true;
            changed = true;
          }}
        }} else if (s.modified && s.orig_start && s.orig_end) {{
          if (s.start !== s.orig_start || s.end !== s.orig_end) datesChanged = true;
          s.start = s.orig_start;
          s.end = s.orig_end;
          s.checkin_time = STD_CHECKIN;
          s.checkout_time = STD_CHECKOUT;
          s.nights = Math.round((parseLocal(s.end) - parseLocal(s.start)) / 86400000);
          s.modified = false;
          changed = true;
        }}
      }});
    }}

    if (Array.isArray(manualData)) {{
      const manualByKey = {{}};
      const manualByDates = {{}};
      manualData.forEach(m => {{
        if (m && m.start && m.end && m.label) {{
          const mId = m.id || `${{m.start}}_${{m.end}}`;
          manualByKey[`manual:${{mId}}`] = m.label;
          manualByDates[`${{m.start}}_${{m.end}}`] = m.label;
        }}
      }});
      allStays.forEach(s => {{
        if (s.category === "owner" || s.category === "direct") {{
          const origPair = `${{s.orig_start || s.start}}_${{s.orig_end || s.end}}`;
          const curPair = `${{s.start}}_${{s.end}}`;
          const matchName = (s.res_key && manualByKey[s.res_key]) || manualByDates[origPair] || manualByDates[curPair];
          if (matchName && s.label !== matchName) {{ s.label = matchName; changed = true; }}
        }}
      }});
    }}
    if (otaData && typeof otaData === "object") {{
      const airbnbMap = otaData.airbnb || {{}};
      const vrboMap = otaData.vrbo || {{}};
      allStays.forEach(s => {{
        if (s.category === "airbnb" && s.code && airbnbMap[s.code]) {{
          const entry = airbnbMap[s.code];
          s.label = typeof entry === "string" ? entry : (entry.name || s.label);
          changed = true;
        }} else if (s.category === "vrbo") {{
          const origPair = `${{s.orig_start || s.start}}_${{s.orig_end || s.end}}`;
          const curPair = `${{s.start}}_${{s.end}}`;
          const entry = vrboMap[origPair] || vrboMap[curPair];
          if (entry) {{
            if (typeof entry === "string") {{
              s.label = entry;
            }} else {{
              if (entry.name) s.label = entry.name;
              if (entry.id) s.code = entry.id;
              if (entry.url) s.url = entry.url;
            }}
            if (!s.url) s.url = "https://www.vrbo.com/supply/reservations?propertyId=110853247";
            changed = true;
          }}
        }}
      }});
    }}
    if (datesChanged) {{
      allStays.sort((a, b) => (a.start !== b.start ? (a.start > b.start ? 1 : -1) : (a.end > b.end ? 1 : -1)));
      dayLookup = buildDateLookup();
    }}
    if (changed) renderAll();
  }}

  const CAT_COLORS = {{
    open: "#dcfce7",
    owner: "#dbeafe",
    direct: "#ede9fe",
    airbnb: "#ffe4e6",
    vrbo: "#fef3c7",
    muted: "#e2e8f0"
  }};

  function parseLocal(dateStr) {{
    const [y, m, d] = dateStr.split('-').map(Number);
    return new Date(y, m - 1, d);
  }}
  function formatReadableDate(dateStr) {{
    return parseLocal(dateStr).toLocaleDateString('en-US', {{ weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' }});
  }}
  function escapeHtml(str) {{
    return String(str).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }}

  function formatTime12(hhmm) {{
    if (!hhmm) return "";
    const parts = String(hhmm).split(":");
    const h24 = parseInt(parts[0], 10);
    const mm = parseInt(parts[1] || "0", 10);
    if (isNaN(h24)) return hhmm;
    const suffix = h24 >= 12 ? "pm" : "am";
    const h12 = (h24 % 12) === 0 ? 12 : (h24 % 12);
    return mm === 0 ? `${{h12}} ${{suffix}}` : `${{h12}}:${{String(mm).padStart(2, "0")}} ${{suffix}}`;
  }}
  function describeModifications(s) {{
    const parts = [];
    if (s.orig_start && s.start !== s.orig_start) parts.push("Check-In Date");
    if (s.checkin_time && s.checkin_time !== STD_CHECKIN) parts.push(`Check-In Time (${{formatTime12(s.checkin_time)}})`);
    if (s.orig_end && s.end !== s.orig_end) parts.push("Check-Out Date");
    if (s.checkout_time && s.checkout_time !== STD_CHECKOUT) parts.push(`Check-Out Time (${{formatTime12(s.checkout_time)}})`);
    return parts.join(" · ");
  }}

  function isStayActive(stay) {{
    if (!stay) return false;
    const catOk = selectedFilters.size === 0 || selectedFilters.has(stay.category);
    const modOk = !filterModified || Boolean(stay.modified);
    return catOk && modOk;
  }}

  function syncFilterButtons() {{
    const isAll = selectedFilters.size === 0 && !filterModified;
    document.querySelectorAll(".filter-pill").forEach(btn => {{
      const key = btn.getAttribute("data-filter");
      const active = key === "all" ? isAll : (key === "modified" ? filterModified : selectedFilters.has(key));
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    }});
  }}

  function toggleFilter(filter) {{
    if (filter === "all") {{
      selectedFilters.clear();
      filterModified = false;
    }} else if (filter === "modified") {{
      filterModified = !filterModified;
    }} else {{
      if (selectedFilters.has(filter)) {{
        selectedFilters.delete(filter);
      }} else {{
        selectedFilters.add(filter);
      }}
      if (selectedFilters.size === ALL_CATEGORIES.length) {{
        selectedFilters.clear();
      }}
    }}
    syncFilterButtons();
    renderAll();
  }}

  function togglePastStays() {{
    showPast = document.getElementById("showPastToggle").checked;
    renderAll();
  }}

  function jumpToMonth(dateStr) {{
    const dt = parseLocal(dateStr);
    current = new Date(dt.getFullYear(), dt.getMonth(), 1);
    renderCalendar();
    document.getElementById("calendarSection").scrollIntoView({{ behavior: "smooth", block: "start" }});
  }}

  function updateFilterCounts(baseStays) {{
    const counts = {{ all: baseStays.length, owner: 0, direct: 0, airbnb: 0, vrbo: 0, modified: 0 }};
    baseStays.forEach(s => {{
      if (counts[s.category] !== undefined) counts[s.category]++;
      if (s.modified) counts.modified++;
    }});
    const labels = {{
      all: "All",
      owner: "Owner",
      direct: "Direct",
      airbnb: "Airbnb",
      vrbo: "Vrbo",
      modified: "Modified"
    }};
    document.querySelectorAll(".filter-pill").forEach(btn => {{
      const key = btn.getAttribute("data-filter");
      btn.innerText = `${{labels[key]}} (${{counts[key]}})`;
    }});
  }}

  function renderSummary() {{
    const baseStays = showPast ? allStays : allStays.filter(s => s.end >= todayStr);
    updateFilterCounts(baseStays);

    const filtered = baseStays.filter(s => isStayActive(s));
    const totalNights = filtered.reduce((sum, s) => sum + (s.nights || 0), 0);

    document.getElementById("summaryHeading").innerText = showPast ? "All Reservations (Including Past)" : "Upcoming Reservations";
    document.getElementById("summaryTotals").innerText = `${{filtered.length}} ${{filtered.length === 1 ? "Reservation" : "Reservations"}} · ${{totalNights}} ${{totalNights === 1 ? "Night" : "Nights"}}`;

    const listEl = document.getElementById("staysList");
    if (filtered.length === 0) {{
      listEl.innerHTML = `<div style="color:var(--slate-500); font-size:0.88rem; padding:8px 4px; font-weight:600;">No matching reservations found.</div>`;
      return;
    }}

    listEl.innerHTML = filtered.map(s => {{
      const isPast = s.end < todayStr;
      const isLive = s.start <= todayStr && todayStr < s.end;
      const statusChip = isLive
        ? `<span class="status-chip live">In Progress</span>`
        : (isPast ? `<span class="status-chip past">Past</span>` : "");
      const codeHtml = s.url && s.code
        ? `<a href="${{escapeHtml(s.url)}}" target="_blank" rel="noopener noreferrer" class="res-code-link" onclick="event.stopPropagation()" title="Open reservation in ${{escapeHtml(s.typeLabel)}}">${{escapeHtml(s.code)}} &nearr;</a>`
        : (s.code ? `<span class="res-code-pill">${{escapeHtml(s.code)}}</span>` : "");
      const modSummary = s.modified ? describeModifications(s) : "";
      const modHtml = (s.modified && s.res_key)
        ? `<a href="direct_reservations.html?modify=${{encodeURIComponent(s.res_key)}}" class="mod-pill-link" onclick="event.stopPropagation()" title="${{escapeHtml(modSummary ? "Modified: " + modSummary + " — click to edit in Admin" : "View or edit modification in Admin")}}">Modified</a>`
        : "";
      const modNoteHtml = modSummary
        ? `<div class="stay-mod-note">Modified: ${{escapeHtml(modSummary)}}</div>`
        : "";
      return `
        <div class="stay-row${{isPast ? " past" : ""}}" onclick="jumpToMonth('${{s.start}}')" title="Jump calendar to ${{formatReadableDate(s.start)}}">
          <div class="stay-left">
            <span class="cat-badge ${{s.category}}">${{escapeHtml(s.typeLabel)}}</span>
            <div class="stay-details">
              <div class="stay-name">${{escapeHtml(s.label)}} ${{codeHtml}} ${{modHtml}} ${{statusChip}}</div>
              <div class="stay-dates">Check-In: ${{formatReadableDate(s.start)}} &rarr; Check-Out: ${{formatReadableDate(s.end)}}</div>
              ${{modNoteHtml}}
            </div>
          </div>
          <div class="stay-right">
            <span class="nights-pill">${{s.nights}} ${{s.nights === 1 ? "Night" : "Nights"}}</span>
            <span class="jump-hint">View &rarr;</span>
          </div>
        </div>
      `;
    }}).join("");
  }}

  function buildDateLookup() {{
    const map = {{}};
    allStays.forEach(s => {{
      const startDt = parseLocal(s.start);
      const endDt = parseLocal(s.end);
      let curr = new Date(startDt.getFullYear(), startDt.getMonth(), startDt.getDate());
      while (curr < endDt) {{
        const key = `${{curr.getFullYear()}}-${{String(curr.getMonth() + 1).padStart(2, '0')}}-${{String(curr.getDate()).padStart(2, '0')}}`;
        if (!map[key]) map[key] = {{ am: null, pm: null, checkInStay: null }};
        if (key === s.start) {{
          map[key].pm = s;
          map[key].checkInStay = s;
        }} else {{
          map[key].am = s;
          map[key].pm = s;
        }}
        curr.setDate(curr.getDate() + 1);
      }}
      const endKey = s.end;
      if (!map[endKey]) map[endKey] = {{ am: null, pm: null, checkInStay: null }};
      map[endKey].am = s;
    }});
    return map;
  }}

  let dayLookup = buildDateLookup();

  function colorForStay(stay) {{
    if (!stay) return CAT_COLORS.open;
    if (!isStayActive(stay)) return CAT_COLORS.muted;
    return CAT_COLORS[stay.category] || CAT_COLORS.muted;
  }}

  function renderCalendar() {{
    const year = current.getFullYear(), month = current.getMonth();
    const monthNames = ["January","February","March","April","May","June","July","August","September","October","November","December"];
    document.getElementById("monthLabel").innerText = monthNames[month] + " " + year;

    const firstDay = new Date(year, month, 1).getDay();
    const daysInMonth = new Date(year, month + 1, 0).getDate();
    const grid = document.getElementById("daysGrid");
    grid.innerHTML = "";
    let currentMonthHolidays = [];

    for (let i = 0; i < firstDay; i++) {{
      const empty = document.createElement("div");
      empty.className = "day-cell empty";
      grid.appendChild(empty);
    }}

    for (let d = 1; d <= daysInMonth; d++) {{
      const cell = document.createElement("div");
      const dateStr = `${{year}}-${{String(month + 1).padStart(2, '0')}}-${{String(d).padStart(2, '0')}}`;
      const holidayName = holidayCatalog[dateStr] || "";
      let starHtml = "";
      if (holidayName) {{
        starHtml = `<span class="holiday-star" title="${{escapeHtml(holidayName)}}">★</span>`;
        currentMonthHolidays.push({{ day: d, name: holidayName }});
      }}

      cell.className = "day-cell" + (dateStr < todayStr ? " is-past" : "");
      const slot = dayLookup[dateStr] || {{ am: null, pm: null, checkInStay: null }};
      const amColor = colorForStay(slot.am);
      const pmColor = colorForStay(slot.pm);
      const isTurnover = Boolean(slot.am && slot.pm && slot.am !== slot.pm);

      if (isTurnover) {{
        cell.style.background = `linear-gradient(135deg, ${{amColor}} calc(50% - 0.85px), #64748b calc(50% - 0.85px), #64748b calc(50% + 0.85px), ${{pmColor}} calc(50% + 0.85px))`;
      }} else if (amColor !== pmColor) {{
        cell.style.background = `linear-gradient(135deg, ${{amColor}} 50%, ${{pmColor}} 50%)`;
      }} else {{
        cell.style.background = pmColor;
      }}

      const tips = [];
      if (slot.am && slot.pm && slot.am === slot.pm) {{
        tips.push(`${{slot.pm.typeLabel}}: ${{slot.pm.label}} (${{slot.pm.start}} to ${{slot.pm.end}})`);
      }} else {{
        if (slot.am) tips.push(`Check-Out: ${{slot.am.label}} (${{slot.am.typeLabel}})`);
        if (slot.pm) tips.push(`Check-In: ${{slot.pm.label}} (${{slot.pm.typeLabel}})`);
      }}
      if (holidayName) tips.push(`US Holiday: ${{holidayName}}`);
      if (tips.length > 0) cell.title = tips.join(" | ");

      let tagHtml = "";
      const tagStay = slot.checkInStay || (d === 1 && slot.pm ? slot.pm : null);
      if (tagStay) {{
        const isMuted = !isStayActive(tagStay);
        tagHtml = `<div class="day-tag${{isMuted ? " muted" : ""}}">${{escapeHtml(tagStay.label)}}</div>`;
      }}

      const isToday = dateStr === todayStr;
      cell.innerHTML = `<div class="day-top">${{starHtml}}<span class="day-num${{isToday ? " today" : ""}}">${{d}}</span></div>${{tagHtml}}`;
      grid.appendChild(cell);
    }}

    const trailingEmpty = (7 - ((firstDay + daysInMonth) % 7)) % 7;
    for (let i = 0; i < trailingEmpty; i++) {{
      const empty = document.createElement("div");
      empty.className = "day-cell empty";
      grid.appendChild(empty);
    }}

    const holidayContainer = document.getElementById("monthlyHolidays");
    if (currentMonthHolidays.length > 0) {{
      holidayContainer.innerHTML = `<div class="holiday-list-title">${{monthNames[month]}} Holidays</div><ul class="holiday-list">${{currentMonthHolidays.map(h => `<li class="holiday-item"><span style="color:var(--star-color);">★</span> ${{monthNames[month]}} ${{h.day}}: ${{escapeHtml(h.name)}}</li>`).join("")}}</ul>`;
      holidayContainer.style.display = "block";
    }} else {{
      holidayContainer.style.display = "none";
    }}
  }}

  function changeMonth(delta) {{
    current = new Date(current.getFullYear(), current.getMonth() + delta, 1);
    renderCalendar();
  }}
  function goToday() {{
    current = new Date(now.getFullYear(), now.getMonth(), 1);
    renderCalendar();
  }}
  function signOut() {{
    try {{
      localStorage.removeItem("mc_admin_user");
      localStorage.removeItem("mc_admin_pass");
      localStorage.removeItem("mc_admin_pat");
    }} catch (e) {{}}
    window.location.href = "direct_reservations.html";
  }}
  function renderAll() {{
    renderSummary();
    renderCalendar();
  }}

  const initPat = getAdminPat();
  if (initPat) {{
    document.getElementById("bookingsWrap").style.display = "flex";
    renderAll();
    hydratePrivateGuestNames(initPat);
  }} else {{
    document.getElementById("authLockCard").style.display = "block";
  }}
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# 6. Combined Dual-Rate Pricing Calendar Builder (pricing.html)
# ---------------------------------------------------------------------------
class CombinedPricingCalendarBuilder:
    def __init__(self, title: str = "Pricing | Mammoth Charm"):
        self.title = title

    def build_html(
        self,
        standard_records: List[Dict[str, Any]],
        discounted_records: List[Dict[str, Any]],
        direct_discount_pct: float = DEFAULT_DIRECT_DISCOUNT_PCT
    ) -> str:
        disc_map = {r["date"]: r["price"] for r in discounted_records}
        combined_records: List[Dict[str, Any]] = []
        for r in standard_records:
            d_str = r["date"]
            combined_records.append({
                "date": d_str,
                "std_price": r["price"],
                "disc_price": disc_map.get(d_str, r["price"]),
                "min_stay": r.get("min_stay", "2"),
                "available": r.get("available", False),
                "holiday": r.get("holiday", "")
            })

        records_json = json.dumps(combined_records)
        now_local = datetime.now(ZoneInfo(TIMEZONE_STR)) if ZoneInfo else datetime.utcnow() - timedelta(hours=7)
        updated_str = f"{now_local.strftime('%b %d, %Y')} at {now_local.strftime('%I:%M %p').lstrip('0').lower()}"

        holiday_map = {}
        for y in range(now_local.year, now_local.year + 3):
            holiday_map.update(calculate_us_holidays(y))
        holidays_json = json.dumps(holiday_map)
        pct_num = int(direct_discount_pct) if direct_discount_pct == int(direct_discount_pct) else round(direct_discount_pct, 2)

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="robots" content="noindex, nofollow">
<title>{self.title}</title>
<style>
  :root {{
    --slate-900: #0f172a; --slate-800: #1e293b; --slate-700: #334155;
    --slate-500: #64748b; --slate-200: #e2e8f0; --slate-100: #f1f5f9;
    --cyan-500: #00c4b3; --cyan-600: #00a89a;
    --bg-avail: #dcfce7; --border-avail: #86efac; --text-direct: #166534;
    --text-standard: #1d4ed8; --text-custom: #6d28d9;
    --bg-unavail: #e2e8f0; --border-unavail: #94a3b8; --bg-past: #f8fafc;
    --header-bg: #00c4b3; --header-text: #0f172a; --star-color: #0f172a;
  }}
  * {{ box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
  body {{ margin: 0; padding: 0; background: var(--slate-100); color: var(--slate-800); min-height: 100vh; overflow-x: hidden; }}

  .admin-header {{ background: var(--slate-900); color: #fff; padding: 16px 24px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; }}
  .brand-title {{ font-size: 1.25rem; font-weight: 900; letter-spacing: 0.05em; text-transform: uppercase; display: flex; align-items: center; gap: 10px; line-height: 1.2; }}
  .header-actions {{ display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }}
  .btn-outline {{ background: transparent; border: 1px solid #475569; color: #cbd5e1; padding: 7px 13px; border-radius: 6px; font-size: 0.82rem; font-weight: 700; cursor: pointer; text-decoration: none; white-space: nowrap; line-height: 1.2; font-family: inherit; }}
  .btn-outline:hover {{ border-color: var(--cyan-500); color: var(--cyan-500); }}
  .btn-outline.active {{ border-color: var(--cyan-500); color: var(--cyan-500); background: rgba(0, 196, 179, 0.12); }}

  .dashboard-wrap {{ width: 100%; max-width: 960px; margin: 0 auto 48px; padding: 0 14px; display: flex; flex-direction: column; gap: 16px; }}
  .page-banner {{ text-align: center; padding: 20px 12px 2px; }}
  .page-banner-title {{ font-size: 1.85rem; font-weight: 900; color: var(--cyan-600); text-transform: uppercase; letter-spacing: 0.03em; margin: 0 0 4px; }}
  .page-banner-sub {{ font-size: 0.96rem; color: #475569; font-weight: 600; margin: 0; }}

  .discount-bar {{ display: none; background: #ffffff; border: 1px solid #cbd5e1; border-radius: 6px; padding: 10px 16px; box-shadow: 0 2px 6px rgba(0,0,0,0.04); justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; }}
  .discount-bar-left {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 0.84rem; font-weight: 700; color: var(--slate-800); }}
  .discount-label-mobile, .pct-suffix-mobile {{ display: none; }}
  .pct-input {{ width: 64px; padding: 5px 8px; border: 1.5px solid #94a3b8; border-radius: 5px; font-size: 0.88rem; font-weight: 800; color: var(--slate-900); text-align: center; }}
  .pct-input:focus {{ outline: 2px solid var(--cyan-500); border-color: transparent; }}
  .discount-bar-actions {{ display: flex; align-items: center; gap: 8px; flex-shrink: 0; }}
  .btn-save-pct {{ background: #e2e8f0; color: #94a3b8; border: none; padding: 7px 15px; border-radius: 6px; font-size: 0.8rem; font-weight: 800; cursor: not-allowed; transition: background 0.15s, color 0.15s; white-space: nowrap; }}
  .btn-save-pct.dirty {{ background: var(--cyan-500); color: var(--slate-900); cursor: pointer; }}
  .btn-save-pct.dirty:hover {{ background: var(--cyan-600); }}
  .btn-save-pct.saving {{ cursor: wait; opacity: 0.7; }}
  .btn-reset-pct {{ display: none; background: #f1f5f9; color: var(--slate-700); border: 1px solid #cbd5e1; padding: 6px 11px; border-radius: 6px; font-size: 0.78rem; font-weight: 700; cursor: pointer; white-space: nowrap; }}
  .btn-reset-pct:hover {{ border-color: var(--slate-700); }}
  .preview-pill {{ display: none; font-size: 0.7rem; font-weight: 800; background: #fef3c7; color: #92400e; border: 1px solid #f59e0b; padding: 2px 8px; border-radius: 999px; text-transform: uppercase; }}
  .pricing-toast {{ display: none; padding: 9px 14px; border-radius: 6px; font-size: 0.82rem; font-weight: 700; }}
  .pricing-toast.ok {{ display: block; background: #f0fdf4; color: #166534; border: 1px solid #86efac; }}
  .pricing-toast.err {{ display: block; background: #fef2f2; color: #dc2626; border: 1px solid #fca5a5; }}

  .cal-container {{ width: 100%; border: 1px solid #cbd5e1; border-radius: 6px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.05); background: #ffffff; }}
  .cal-header {{ display: flex; justify-content: space-between; align-items: center; padding: 14px 18px; background: var(--slate-900); color: #ffffff; }}
  .cal-title {{ font-size: 1.35rem; font-weight: 800; margin: 0; color: #ffffff; letter-spacing: -0.01em; }}
  .nav-btns {{ display: flex; gap: 8px; align-items: center; }}
  .nav-btn {{ background: var(--cyan-500); border: none; color: var(--slate-900); padding: 8px 14px; border-radius: 6px; cursor: pointer; font-weight: 700; font-size: 0.88rem; transition: background 0.15s; white-space: nowrap; }}
  .nav-btn:hover {{ background: var(--cyan-600); }}

  .legend {{ display: flex; gap: 10px; padding: 10px 18px; background: #f8fafc; border-bottom: 1px solid #e2e8f0; align-items: center; justify-content: space-between; flex-wrap: wrap; }}
  .legend-items {{ display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }}
  .legend-pill {{ display: inline-flex; align-items: center; padding: 4px 10px; border-radius: 4px; font-size: 0.78rem; font-weight: 800; }}
  .pill-avail {{ background: var(--bg-avail); color: var(--text-direct); border: 1px solid var(--border-avail); }}
  .pill-unavail {{ background: var(--bg-unavail); color: #334155; border: 1px solid var(--border-unavail); }}
  .pill-direct-rate {{ background: #ffffff; color: var(--text-direct); border: 1.5px solid #86efac; }}
  .pill-standard-rate {{ background: #ffffff; color: var(--text-standard); border: 1.5px solid #93c5fd; }}
  .pill-holiday {{ background: transparent; color: var(--star-color); font-weight: 800; font-size: 0.82rem; padding: 0 2px; }}
  .updated-label {{ color: #64748b; font-size: 0.74rem; font-weight: 500; }}

  .quote-prompt {{ background: #f0fdfa; border-bottom: 1px solid #ccfbf1; padding: 6px 18px; font-size: 0.8rem; font-weight: 600; color: #0f766e; display: flex; justify-content: space-between; align-items: center; min-height: 36px; gap: 8px; }}
  .clear-btn {{ background: #ffffff; border: 1px solid #0f766e; color: #0f766e; border-radius: 4px; padding: 3px 10px; font-size: 0.74rem; font-weight: 700; cursor: pointer; display: none; margin-left: auto; transition: all 0.15s; white-space: nowrap; }}
  .clear-btn:hover {{ background: #0f766e; color: #ffffff; }}

  .weekdays {{ display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); background: #f1f5f9; border-bottom: 1px solid #e2e8f0; text-align: center; font-weight: 700; font-size: 0.8rem; padding: 8px 0; color: #334155; }}
  .days-grid {{ display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 1px; background: #cbd5e1; }}
  .day-cell {{ min-height: 86px; background: #fff; padding: 6px; display: flex; flex-direction: column; justify-content: space-between; transition: background 0.12s; user-select: none; min-width: 0; overflow: hidden; }}
  .day-cell.empty {{ background: var(--bg-past); }}
  .day-cell.avail {{ background: var(--bg-avail); cursor: pointer; }}
  .day-cell.avail:hover {{ filter: brightness(0.96); }}
  .day-cell.unavail {{ background: var(--bg-unavail); }}
  .day-cell.unavail.turnaround-checkin-booked {{ background: linear-gradient(135deg, var(--bg-avail) 50%, var(--bg-unavail) 50%); }}
  .day-cell.unavail.turnaround-past-booked {{ background: linear-gradient(135deg, var(--bg-past) 50%, var(--bg-unavail) 50%); }}
  .day-cell.avail.turnaround-checkout-avail {{ background: linear-gradient(135deg, var(--bg-unavail) 50%, var(--bg-avail) 50%); }}
  .day-cell.unavail.checkout-eligible {{ cursor: pointer; outline: 2.5px dashed #0d9488; outline-offset: -2.5px; }}
  .day-cell.unavail.checkout-eligible:hover {{ filter: brightness(0.95); }}
  .day-cell.selected-endpoint {{ background: var(--header-bg) !important; color: var(--header-text) !important; outline: none !important; }}
  .day-cell.selected-endpoint .price-direct {{ color: #0f172a !important; }}
  .day-cell.selected-endpoint .price-standard {{ color: #1e3a8a !important; }}
  .day-cell.selected-endpoint .min-stay, .day-cell.selected-endpoint .day-num {{ color: var(--header-text) !important; }}
  .day-cell.in-range {{ background: #ccfbf1 !important; }}

  .day-top {{ display: flex; justify-content: space-between; align-items: flex-start; width: 100%; height: 16px; }}
  .holiday-star {{ font-size: 0.98rem; color: var(--star-color); line-height: 1; }}
  .day-num {{ font-size: 0.84rem; font-weight: 700; text-align: right; color: #475569; margin-left: auto; line-height: 1; }}
  .day-content {{ text-align: center; margin: auto 0; width: 100%; display: flex; flex-direction: column; align-items: center; gap: 1px; }}
  .price-line {{ font-size: 0.94rem; font-weight: 800; display: block; line-height: 1.15; white-space: nowrap; }}
  .price-direct {{ color: var(--text-direct); }}
  .price-standard {{ color: var(--text-standard); }}
  .min-stay {{ font-size: 0.7rem; color: #334155; display: block; margin-top: 2px; font-weight: 600; line-height: 1.1; white-space: nowrap; }}
  .endpoint-badge {{ font-size: 0.62rem; font-weight: 800; text-transform: uppercase; background: #0f172a; color: #fff; padding: 2px 5px; border-radius: 3px; display: inline-block; margin-top: 2px; white-space: nowrap; letter-spacing: 0.02em; }}

  .quote-card {{ background: #f8fafc; border-top: 2px solid var(--header-bg); padding: 14px 18px; display: none; }}
  .quote-grid {{ display: flex; flex-direction: column; gap: 12px; }}
  .quote-dates-col {{ font-size: 0.9rem; color: #334155; line-height: 1.4; }}
  .quote-compare {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }}
  .rate-box {{ background: #ffffff; border: 1px solid #cbd5e1; border-radius: 6px; padding: 11px 14px; display: flex; flex-direction: column; gap: 4px; }}
  .rate-box.custom {{ border-color: #c4b5fd; background: #f5f3ff; }}
  .rate-box.direct {{ border-color: #86efac; background: #f0fdf4; }}
  .rate-box.standard {{ border-color: #93c5fd; background: #eff6ff; }}
  .rate-box-top {{ display: flex; justify-content: space-between; align-items: center; gap: 6px; flex-wrap: wrap; }}
  .rate-box-label {{ font-size: 0.7rem; font-weight: 800; text-transform: uppercase; letter-spacing: 0.04em; display: flex; align-items: center; gap: 4px; flex-wrap: wrap; }}
  .rate-box.custom .rate-box-label {{ color: var(--text-custom); }}
  .rate-box.direct .rate-box-label {{ color: var(--text-direct); }}
  .rate-box.standard .rate-box-label {{ color: var(--text-standard); }}
  .save-pill {{ font-size: 0.68rem; font-weight: 800; padding: 3px 8px; border-radius: 999px; white-space: nowrap; }}
  .save-pill.custom {{ background: #e9d5ff; color: #5b21b6; }}
  .save-pill.direct {{ background: #bbf7d0; color: #14532d; }}
  .custom-pct-inline {{ width: 46px; padding: 1px 4px; border: 1.5px solid #a78bfa; border-radius: 4px; font-size: 0.74rem; font-weight: 800; color: var(--text-custom); background: #ffffff; text-align: center; }}
  .custom-pct-inline:focus {{ outline: 2px solid var(--text-custom); border-color: transparent; }}
  .rate-box-total {{ font-size: 1.28rem; font-weight: 900; line-height: 1.15; }}
  .rate-box.custom .rate-box-total {{ color: var(--text-custom); }}
  .rate-box.direct .rate-box-total {{ color: var(--text-direct); }}
  .rate-box.standard .rate-box-total {{ color: var(--text-standard); }}
  .rate-box-sub {{ font-size: 0.74rem; font-weight: 600; color: #475569; }}
  .rate-box-actions {{ display: flex; gap: 6px; margin-top: 6px; flex-wrap: wrap; }}
  .rate-act-btn {{ background: #ffffff; border: 1px solid #cbd5e1; color: var(--slate-800); border-radius: 5px; padding: 4px 9px; font-size: 0.72rem; font-weight: 800; cursor: pointer; transition: all 0.15s; white-space: nowrap; }}
  .rate-act-btn:hover {{ border-color: var(--slate-900); color: var(--slate-900); }}
  .rate-box.custom .rate-act-btn.email-btn {{ border-color: #a78bfa; color: var(--text-custom); }}
  .rate-box.custom .rate-act-btn.email-btn:hover {{ background: var(--text-custom); border-color: var(--text-custom); color: #ffffff; }}
  .rate-box.direct .rate-act-btn.email-btn {{ border-color: #4ade80; color: var(--text-direct); }}
  .rate-box.direct .rate-act-btn.email-btn:hover {{ background: var(--text-direct); border-color: var(--text-direct); color: #ffffff; }}
  .admin-only-btn {{ display: none; }}
  .email-quote-panel {{ display: none; margin-top: 12px; padding: 14px; background: #ffffff; border: 1.5px solid var(--cyan-500); border-radius: 8px; flex-direction: column; gap: 10px; }}
  .email-panel-head {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }}
  .email-panel-title {{ font-size: 0.88rem; font-weight: 800; color: var(--slate-900); }}
  .email-panel-close {{ background: transparent; border: none; color: var(--slate-500); font-size: 1rem; font-weight: 800; cursor: pointer; padding: 2px 6px; }}
  .email-panel-close:hover {{ color: var(--slate-900); }}
  .email-setup-box {{ display: none; background: #fffbeb; border: 1px solid #fcd34d; border-radius: 6px; padding: 10px 12px; font-size: 0.78rem; color: #92400e; }}
  .email-setup-row {{ display: flex; gap: 8px; margin-top: 8px; flex-wrap: wrap; }}
  .email-form-grid {{ display: grid; grid-template-columns: 1.2fr 1fr; gap: 10px; }}
  .email-input {{ width: 100%; padding: 8px 10px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 0.84rem; color: var(--slate-900); font-family: inherit; }}
  .email-input:focus {{ outline: 2px solid var(--cyan-500); border-color: transparent; }}
  .email-actions {{ display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }}
  .btn-send-email {{ background: var(--cyan-500); color: var(--slate-900); border: none; padding: 8px 16px; border-radius: 6px; font-size: 0.82rem; font-weight: 800; cursor: pointer; white-space: nowrap; }}
  .btn-send-email:hover:not(:disabled) {{ background: var(--cyan-600); }}
  .btn-send-email:disabled {{ opacity: 0.55; cursor: not-allowed; }}
  .email-url-toggle {{ background: transparent; border: none; color: var(--slate-500); font-size: 0.72rem; font-weight: 700; cursor: pointer; text-decoration: underline; padding: 0; }}
  .email-status {{ font-size: 0.8rem; font-weight: 700; display: none; }}
  .email-status.ok {{ display: block; color: #166534; }}
  .email-status.err {{ display: block; color: #dc2626; }}
  .quote-error {{ color: #be123c; font-size: 0.85rem; font-weight: 700; }}

  .monthly-holidays {{ background: #f8fafc; padding: 12px 18px; font-size: 0.85rem; color: #334155; border-top: 1px solid #cbd5e1; }}
  .holiday-list-title {{ font-weight: 800; margin-bottom: 6px; color: #0f172a; text-transform: uppercase; font-size: 0.75rem; letter-spacing: 0.05em; }}
  .holiday-list {{ margin: 0; padding: 0; list-style: none; display: flex; flex-wrap: wrap; gap: 12px 24px; }}
  .holiday-item {{ display: flex; align-items: center; gap: 6px; font-weight: 500; }}

  @media (max-width: 760px) {{
    .quote-compare {{ grid-template-columns: 1fr; }}
    .email-form-grid {{ grid-template-columns: 1fr; }}
  }}
  @media (max-width: 650px) {{
    .admin-header {{ flex-direction: column; align-items: center; justify-content: center; padding: 12px 8px; gap: 10px; }}
    .brand-title {{ font-size: 1.05rem; justify-content: center; text-align: center; }}
    .header-actions {{ width: 100%; justify-content: center; flex-wrap: nowrap; gap: 5px; }}
    .btn-outline {{ padding: 6px 7px; font-size: 0.71rem; flex-shrink: 0; }}
    .page-banner-title {{ font-size: 1.35rem; }}
    .page-banner-sub {{ font-size: 0.84rem; }}
    .discount-bar {{ padding: 9px 12px; flex-wrap: nowrap; gap: 8px; }}
    .discount-bar-left {{ font-size: 0.78rem; gap: 5px; flex-wrap: nowrap; min-width: 0; }}
    .discount-label-desktop, .pct-suffix-desktop, .preview-pill {{ display: none !important; }}
    .discount-label-mobile, .pct-suffix-mobile {{ display: inline; }}
    .pct-input {{ width: 52px; padding: 4px 6px; font-size: 0.82rem; }}
    .btn-save-pct {{ padding: 6px 12px; font-size: 0.76rem; }}
    .btn-reset-pct {{ padding: 5px 8px; font-size: 0.72rem; }}
    .cal-header {{ padding: 10px 12px; gap: 6px; }}
    .cal-title {{ font-size: 1.05rem; }}
    .nav-btns {{ gap: 4px; }}
    .nav-btn {{ padding: 6px 9px; font-size: 0.74rem; border-radius: 5px; }}
    .legend {{ padding: 8px 10px; gap: 6px; }}
    .legend-items {{ gap: 5px; }}
    .legend-pill {{ padding: 3px 6px; font-size: 0.65rem; }}
    .pill-holiday {{ font-size: 0.7rem; }}
    .updated-label {{ font-size: 0.65rem; width: 100%; }}
    .quote-prompt {{ padding: 5px 10px; font-size: 0.68rem; min-height: 30px; }}
    .clear-btn {{ padding: 2px 8px; font-size: 0.68rem; }}
    .weekdays {{ font-size: 0.68rem; padding: 5px 0; }}
    .day-cell {{ min-height: 60px; padding: 3px 2px; }}
    .day-top {{ height: 12px; }}
    .holiday-star {{ font-size: 0.72rem; }}
    .day-num {{ font-size: 0.68rem; }}
    .price-line {{ font-size: 0.68rem; letter-spacing: -0.02em; }}
    .min-stay {{ font-size: 0.48rem; letter-spacing: -0.02em; margin-top: 1px; }}
    .endpoint-badge {{ font-size: 0.44rem; padding: 1px 2px; letter-spacing: 0; }}
    .day-cell.unavail.checkout-eligible {{ outline-width: 2px; outline-offset: -2px; }}
    .quote-card {{ padding: 10px 12px; }}
    .rate-box {{ padding: 8px 10px; }}
    .rate-box-total {{ font-size: 1.08rem; }}
    .monthly-holidays {{ padding: 8px 10px; font-size: 0.74rem; }}
    .holiday-list {{ flex-direction: column; gap: 3px; }}
  }}
  @media (max-width: 380px) {{
    .header-actions {{ gap: 3px; }}
    .btn-outline {{ padding: 5px 5px; font-size: 0.64rem; }}
  }}
</style>
</head>
<body>

  <header class="admin-header">
    <div class="brand-title">MAMMOTH CHARM</div>
    <div class="header-actions">
      <a href="direct_reservations.html" class="btn-outline">Admin</a>
      <a href="reservations.html" class="btn-outline">Reservations</a>
      <a href="pricing.html" class="btn-outline active">Pricing</a>
      <a href="calendar_cleaner.html" class="btn-outline">Cleaning</a>
      <button type="button" class="btn-outline" onclick="signOut()">Sign Out</button>
    </div>
  </header>

  <div class="dashboard-wrap">

    <div class="page-banner">
      <h1 class="page-banner-title">PRICING</h1>
      <p class="page-banner-sub">Direct Rates &amp; Standard STR Rates</p>
    </div>

    <div class="discount-bar" id="discountBar">
      <div class="discount-bar-left">
        <label for="directPctInput" class="discount-label-desktop">Direct Rate Discount:</label>
        <label for="directPctInput" class="discount-label-mobile">Direct Discount:</label>
        <input type="number" id="directPctInput" class="pct-input" min="0" max="90" step="1" value="{pct_num}" oninput="previewDirectDiscount()">
        <span class="pct-suffix-desktop">% off Standard</span>
        <span class="pct-suffix-mobile">%</span>
        <span class="preview-pill" id="previewPill">Unsaved Preview</span>
      </div>
      <div class="discount-bar-actions">
        <button type="button" class="btn-reset-pct" id="resetPctBtn" onclick="resetDirectDiscount()">Reset</button>
        <button type="button" class="btn-save-pct" id="savePctBtn" onclick="saveDirectDiscount()" disabled>Save</button>
      </div>
    </div>
    <div id="pricingToast" class="pricing-toast"></div>

    <div class="cal-container">
      <div class="cal-header">
        <h2 class="cal-title" id="monthLabel">Loading...</h2>
        <div class="nav-btns">
          <button class="nav-btn" id="prevBtn" onclick="changeMonth(-1)" style="display: none;">&#8592; Prev</button>
          <button class="nav-btn" onclick="goToday()">Today</button>
          <button class="nav-btn" onclick="changeMonth(1)">Next &#8594;</button>
        </div>
      </div>
      <div class="legend">
        <div class="legend-items">
          <span class="legend-pill pill-avail">Available</span>
          <span class="legend-pill pill-unavail">Unavailable</span>
          <span class="legend-pill pill-direct-rate">$ Direct Rate</span>
          <span class="legend-pill pill-standard-rate">$ Standard Rate</span>
          <span class="pill-holiday">★ US Holiday</span>
        </div>
        <span class="updated-label">Updated: {updated_str}</span>
      </div>
      <div class="quote-prompt">
        <span id="promptText">Click an available Check-In and Check-Out date to compare rates.</span>
        <button class="clear-btn" id="clearBtn" onclick="clearSelection()">Clear Dates</button>
      </div>
      <div class="weekdays">
        <div>Sun</div><div>Mon</div><div>Tue</div><div>Wed</div><div>Thu</div><div>Fri</div><div>Sat</div>
      </div>
      <div class="days-grid" id="daysGrid"></div>

      <div class="quote-card" id="quoteCard">
        <div id="quoteError" class="quote-error" style="display: none;"></div>
        <div class="quote-grid" id="quoteGrid">
          <div class="quote-dates-col" id="quoteDetails"></div>
          <div class="quote-compare">
            <div class="rate-box custom">
              <div class="rate-box-top">
                <span class="rate-box-label">
                  <span>Custom</span>
                  <input type="number" id="customPctInput" class="custom-pct-inline" min="0" max="90" step="1" value="25" oninput="handleCustomPctChange()" aria-label="Custom discount percentage">
                  <span>% Off</span>
                </span>
                <span class="save-pill custom" id="customSavePill"></span>
              </div>
              <span class="rate-box-total" id="customTotal">$0</span>
              <span class="rate-box-sub" id="customSub"></span>
              <div class="rate-box-actions">
                <button type="button" class="rate-act-btn" onclick="copyTextQuote('custom', this)" title="Copy plain-text quote for texting">Copy Quote</button>
                <button type="button" class="rate-act-btn email-btn admin-only-btn" onclick="openEmailQuote('custom')" title="Send styled HTML quote email from Gmail">Email Quote</button>
              </div>
            </div>
            <div class="rate-box direct">
              <div class="rate-box-top">
                <span class="rate-box-label" id="directBoxLabel">Direct Rate</span>
                <span class="save-pill direct" id="directSavePill"></span>
              </div>
              <span class="rate-box-total" id="directTotal">$0</span>
              <span class="rate-box-sub" id="directSub"></span>
              <div class="rate-box-actions">
                <button type="button" class="rate-act-btn" onclick="copyTextQuote('direct', this)" title="Copy plain-text quote for texting">Copy Quote</button>
                <button type="button" class="rate-act-btn email-btn admin-only-btn" onclick="openEmailQuote('direct')" title="Send styled HTML quote email from Gmail">Email Quote</button>
              </div>
            </div>
            <div class="rate-box standard">
              <div class="rate-box-top">
                <span class="rate-box-label">Standard Rate</span>
              </div>
              <span class="rate-box-total" id="stdTotal">$0</span>
              <span class="rate-box-sub" id="stdSub"></span>
            </div>
          </div>
          <div class="email-quote-panel" id="emailQuotePanel">
            <div class="email-panel-head">
              <span class="email-panel-title" id="emailPanelTitle">Email Quote</span>
              <button type="button" class="email-panel-close" onclick="closeEmailQuote()" aria-label="Close">&times;</button>
            </div>
            <div class="email-setup-box" id="emailSetupBox">
              <div><strong>One-time setup:</strong> Paste your Google Apps Script Web App URL below to enable HTML quote emails from your Gmail.</div>
              <div class="email-setup-row">
                <input type="url" id="quoteEmailUrlInput" class="email-input" style="flex:1; min-width:220px;" placeholder="https://script.google.com/macros/s/.../exec">
                <button type="button" class="btn-send-email" id="saveEmailUrlBtn" onclick="saveQuoteEmailUrl()">Save URL</button>
              </div>
            </div>
            <div class="email-form-grid">
              <input type="email" id="quoteRecipientEmail" class="email-input" placeholder="Guest Email Address *" required>
              <input type="text" id="quoteRecipientName" class="email-input" placeholder="Guest First Name (optional)">
            </div>
            <textarea id="quotePersonalNote" class="email-input" rows="2" placeholder="Optional personal note (e.g., Welcome back! Happy to offer you a special return-guest rate.)"></textarea>
            <div class="email-actions">
              <div style="display:flex; align-items:center; gap:10px; flex-wrap:wrap;">
                <button type="button" class="btn-send-email" id="sendEmailQuoteBtn" onclick="sendEmailQuote()">Send HTML Email</button>
                <span id="emailQuoteStatus" class="email-status"></span>
              </div>
              <button type="button" class="email-url-toggle" onclick="toggleEmailUrlSetup()">Configure Gmail URL</button>
            </div>
          </div>
        </div>
      </div>

      <div class="monthly-holidays" id="monthlyHolidays" style="display: none;"></div>
    </div>

  </div>

<script>
  const rawData = {records_json};
  const holidayCatalog = {holidays_json};
  const CLEANING_FEE = {CLEANING_FEE};
  const GITHUB_OWNER = "davidvargas72";
  const GITHUB_REPO = "mammothcharm";
  const PRICING_SETTINGS_PATH = "pricing_settings.json";
  const CUSTOM_PCT_STORAGE_KEY = "mc_custom_discount_pct";

  let savedDirectPct = {pct_num};
  let activeDirectPct = {pct_num};
  let customPct = 25;
  let pricingSettingsSha = null;
  let pricingSettingsObj = {{}};
  let quoteEmailUrl = "";
  let pricingToastTimer = null;
  let latestQuoteData = null;
  let activeEmailTier = "custom";

  try {{
    const savedCustom = parseFloat(localStorage.getItem(CUSTOM_PCT_STORAGE_KEY));
    if (!isNaN(savedCustom) && savedCustom >= 0 && savedCustom <= 90) customPct = savedCustom;
  }} catch (e) {{}}
  document.getElementById("customPctInput").value = customPct;

  const dataMap = {{}};
  rawData.forEach(item => {{ dataMap[item.date] = item; }});

  const now = new Date();
  const minYear = now.getFullYear(), minMonth = now.getMonth();
  let current = new Date(minYear, minMonth, 1);
  let checkInDate = null, checkOutDate = null;

  function getAdminPat() {{
    try {{ return localStorage.getItem("mc_admin_pat") || ""; }} catch (e) {{ return ""; }}
  }}
  function formatPctLabel(val) {{
    return Number.isInteger(val) ? String(val) : String(Math.round(val * 100) / 100);
  }}
  function calcDirectPrice(stdPrice) {{
    return Math.round(parseFloat(stdPrice || 0) * (1 - activeDirectPct / 100));
  }}
  function calcCustomPrice(stdPrice) {{
    return Math.round(parseFloat(stdPrice || 0) * (1 - customPct / 100));
  }}
  function showPricingToast(msg, isError) {{
    const el = document.getElementById("pricingToast");
    el.className = "pricing-toast " + (isError ? "err" : "ok");
    el.innerText = msg;
    if (pricingToastTimer) clearTimeout(pricingToastTimer);
    pricingToastTimer = setTimeout(() => {{ el.className = "pricing-toast"; }}, 7000);
  }}
  function updateDiscountBarState() {{
    const rawVal = parseFloat(document.getElementById("directPctInput").value);
    const isValid = !isNaN(rawVal) && rawVal >= 0 && rawVal <= 90;
    const isDirty = isValid && Math.abs(rawVal - savedDirectPct) > 0.001;
    document.getElementById("previewPill").style.display = isDirty ? "inline-block" : "none";
    document.getElementById("resetPctBtn").style.display = isDirty ? "inline-block" : "none";
    const saveBtn = document.getElementById("savePctBtn");
    saveBtn.disabled = !isDirty;
    saveBtn.classList.toggle("dirty", isDirty);
  }}
  function previewDirectDiscount() {{
    const val = parseFloat(document.getElementById("directPctInput").value);
    updateDiscountBarState();
    if (isNaN(val) || val < 0 || val > 90) return;
    activeDirectPct = val;
    renderCalendar();
    if (checkInDate && checkOutDate) calculateQuote();
  }}
  function resetDirectDiscount() {{
    activeDirectPct = savedDirectPct;
    document.getElementById("directPctInput").value = savedDirectPct;
    updateDiscountBarState();
    renderCalendar();
    if (checkInDate && checkOutDate) calculateQuote();
  }}
  async function loadPricingSettingsFromGitHub() {{
    const pat = getAdminPat();
    if (!pat) return;
    document.getElementById("discountBar").style.display = "flex";
    document.querySelectorAll(".admin-only-btn").forEach(el => {{ el.style.display = "inline-block"; }});
    try {{
      const url = `https://api.github.com/repos/${{GITHUB_OWNER}}/${{GITHUB_REPO}}/contents/${{PRICING_SETTINGS_PATH}}?t=${{Date.now()}}`;
      const res = await fetch(url, {{
        headers: {{ "Authorization": `Bearer ${{pat}}`, "Accept": "application/vnd.github+json" }}
      }});
      if (res.status === 404) {{
        pricingSettingsSha = null;
        pricingSettingsObj = {{}};
        return;
      }}
      if (res.ok) {{
        const data = await res.json();
        pricingSettingsSha = data.sha;
        const decoded = atob(data.content.replace(/\\n/g, ""));
        const parsed = JSON.parse(decoded || "{{}}");
        if (parsed && typeof parsed === "object") {{
          pricingSettingsObj = parsed;
          if (typeof parsed.quote_email_url === "string") {{
            quoteEmailUrl = parsed.quote_email_url.trim();
            const urlInp = document.getElementById("quoteEmailUrlInput");
            if (urlInp) urlInp.value = quoteEmailUrl;
          }}
          if (typeof parsed.direct_discount_pct === "number" && parsed.direct_discount_pct >= 0 && parsed.direct_discount_pct <= 90) {{
            savedDirectPct = parsed.direct_discount_pct;
            activeDirectPct = savedDirectPct;
            document.getElementById("directPctInput").value = savedDirectPct;
            updateDiscountBarState();
            renderCalendar();
            if (checkInDate && checkOutDate) calculateQuote();
          }}
        }}
      }}
    }} catch (e) {{}}
  }}
  async function savePricingSettingsPatch(patchObj, commitMsg) {{
    const pat = getAdminPat();
    if (!pat) throw new Error("Sign in via Admin first.");
    const getUrl = `https://api.github.com/repos/${{GITHUB_OWNER}}/${{GITHUB_REPO}}/contents/${{PRICING_SETTINGS_PATH}}?t=${{Date.now()}}`;
    const getRes = await fetch(getUrl, {{
      headers: {{ "Authorization": `Bearer ${{pat}}`, "Accept": "application/vnd.github+json" }}
    }});
    let latestSha = pricingSettingsSha;
    let baseObj = Object.assign({{}}, pricingSettingsObj);
    if (getRes.status === 404) {{
      latestSha = null;
    }} else if (getRes.ok) {{
      const data = await getRes.json();
      latestSha = data.sha;
      const decoded = atob(data.content.replace(/\\n/g, ""));
      const parsed = JSON.parse(decoded || "{{}}");
      if (parsed && typeof parsed === "object") baseObj = parsed;
    }} else {{
      throw new Error(`GitHub API error (${{getRes.status}}). Sign in again via Admin.`);
    }}
    const merged = Object.assign({{}}, baseObj, patchObj, {{ updated_at: new Date().toISOString() }});
    const jsonStr = JSON.stringify(merged, null, 2) + "\\n";
    const base64Content = btoa(unescape(encodeURIComponent(jsonStr)));
    const payload = {{ message: commitMsg, content: base64Content }};
    if (latestSha) payload.sha = latestSha;

    const putUrl = `https://api.github.com/repos/${{GITHUB_OWNER}}/${{GITHUB_REPO}}/contents/${{PRICING_SETTINGS_PATH}}`;
    const putRes = await fetch(putUrl, {{
      method: "PUT",
      headers: {{
        "Authorization": `Bearer ${{pat}}`,
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json"
      }},
      body: JSON.stringify(payload)
    }});
    if (!putRes.ok) {{
      const errData = await putRes.json().catch(() => ({{}}));
      throw new Error(errData.message || `Failed to save settings (${{putRes.status}})`);
    }}
    const result = await putRes.json();
    pricingSettingsSha = result.content.sha;
    pricingSettingsObj = merged;
    return merged;
  }}
  async function saveDirectDiscount() {{
    const pat = getAdminPat();
    if (!pat) return;
    const rawVal = parseFloat(document.getElementById("directPctInput").value);
    if (isNaN(rawVal) || rawVal < 0 || rawVal > 90) {{
      showPricingToast("Please enter a discount percentage between 0 and 90.", true);
      return;
    }}
    const newPct = Math.round(rawVal * 100) / 100;
    const btn = document.getElementById("savePctBtn");
    btn.disabled = true;
    btn.classList.add("saving");
    btn.innerText = "Saving...";
    try {{
      await savePricingSettingsPatch({{ direct_discount_pct: newPct }}, `Update Direct Rate discount to ${{formatPctLabel(newPct)}}% off`);
      savedDirectPct = newPct;
      activeDirectPct = newPct;
      document.getElementById("directPctInput").value = newPct;
      updateDiscountBarState();
      renderCalendar();
      if (checkInDate && checkOutDate) calculateQuote();
      showPricingToast(`Saved Direct Rate discount (${{formatPctLabel(newPct)}}% off)! Calendars will update within ~30–60 seconds.`, false);
    }} catch (err) {{
      showPricingToast("Error: " + err.message, true);
    }} finally {{
      btn.classList.remove("saving");
      btn.innerText = "Save";
      updateDiscountBarState();
    }}
  }}
  function getTierQuote(tier) {{
    if (!latestQuoteData) return null;
    if (tier === "direct") {{
      return {{
        tier: "direct",
        label: `Direct Rate (${{formatPctLabel(latestQuoteData.directPct)}}% Off)`,
        discountPct: latestQuoteData.directPct,
        nightly: latestQuoteData.directSubtotal,
        total: latestQuoteData.directTotal,
        savings: latestQuoteData.directSavings,
        stdTotal: latestQuoteData.stdTotal,
        stdNightly: latestQuoteData.stdSubtotal,
        cleaningFee: CLEANING_FEE,
        nights: latestQuoteData.nights,
        checkInDisplay: latestQuoteData.checkInDisplay,
        checkOutDisplay: latestQuoteData.checkOutDisplay
      }};
    }}
    return {{
      tier: "custom",
      label: `Special Rate (${{formatPctLabel(latestQuoteData.customPct)}}% Off)`,
      discountPct: latestQuoteData.customPct,
      nightly: latestQuoteData.customSubtotal,
      total: latestQuoteData.customTotal,
      savings: latestQuoteData.customSavings,
      stdTotal: latestQuoteData.stdTotal,
      stdNightly: latestQuoteData.stdSubtotal,
      cleaningFee: CLEANING_FEE,
      nights: latestQuoteData.nights,
      checkInDisplay: latestQuoteData.checkInDisplay,
      checkOutDisplay: latestQuoteData.checkOutDisplay
    }};
  }}
  function copyTextQuote(tier, btnEl) {{
    const q = getTierQuote(tier);
    if (!q) return;
    const nightWord = q.nights === 1 ? "Night" : "Nights";
    const lines = [
      `Mammoth Charm Quote`,
      `${{q.checkInDisplay}} – ${{q.checkOutDisplay}} (${{q.nights}} ${{nightWord}})`,
      `${{q.label}}: $${{q.total.toLocaleString()}} total`,
      `($${{q.nightly.toLocaleString()}} nightly + $${{q.cleaningFee}} cleaning fee)`
    ];
    if (q.savings > 0) {{
      lines.push(`Saves $${{q.savings.toLocaleString()}} vs. Standard Rate ($${{q.stdTotal.toLocaleString()}})`);
    }}
    const text = lines.join("\\n");
    if (navigator.clipboard && navigator.clipboard.writeText) {{
      navigator.clipboard.writeText(text).then(() => {{
        if (btnEl) {{
          const orig = btnEl.innerText;
          btnEl.innerText = "Copied \u2713";
          setTimeout(() => {{ btnEl.innerText = orig; }}, 2000);
        }}
      }}).catch(() => showPricingToast("Could not access clipboard.", true));
    }}
  }}
  function openEmailQuote(tier) {{
    activeEmailTier = tier;
    const q = getTierQuote(tier);
    if (!q) return;
    const panel = document.getElementById("emailQuotePanel");
    document.getElementById("emailPanelTitle").innerText = `Email ${{q.label}} — $${{q.total.toLocaleString()}}`;
    document.getElementById("emailQuoteStatus").className = "email-status";
    document.getElementById("emailQuoteStatus").innerText = "";
    document.getElementById("emailSetupBox").style.display = quoteEmailUrl ? "none" : "block";
    panel.style.display = "flex";
    panel.scrollIntoView({{ behavior: "smooth", block: "nearest" }});
  }}
  function closeEmailQuote() {{
    document.getElementById("emailQuotePanel").style.display = "none";
  }}
  function toggleEmailUrlSetup() {{
    const box = document.getElementById("emailSetupBox");
    box.style.display = (box.style.display === "block") ? "none" : "block";
  }}
  async function saveQuoteEmailUrl() {{
    const inp = document.getElementById("quoteEmailUrlInput");
    const val = (inp ? inp.value : "").trim();
    if (!val || !val.startsWith("https://script.google.com/")) {{
      showPricingToast("Please enter a valid Google Apps Script Web App URL (https://script.google.com/...).", true);
      return;
    }}
    const btn = document.getElementById("saveEmailUrlBtn");
    btn.disabled = true;
    btn.innerText = "Saving...";
    try {{
      await savePricingSettingsPatch({{ quote_email_url: val }}, "Save Gmail quote email Web App URL");
      quoteEmailUrl = val;
      document.getElementById("emailSetupBox").style.display = "none";
      showPricingToast("Saved Gmail Web App URL! You can now send HTML quote emails.", false);
    }} catch (err) {{
      showPricingToast("Error saving URL: " + err.message, true);
    }} finally {{
      btn.disabled = false;
      btn.innerText = "Save URL";
    }}
  }}
  async function sendEmailQuote() {{
    const pat = getAdminPat();
    const statusEl = document.getElementById("emailQuoteStatus");
    const btn = document.getElementById("sendEmailQuoteBtn");
    const q = getTierQuote(activeEmailTier);
    const to = (document.getElementById("quoteRecipientEmail").value || "").trim();
    const guestName = (document.getElementById("quoteRecipientName").value || "").trim();
    const note = (document.getElementById("quotePersonalNote").value || "").trim();

    if (!quoteEmailUrl) {{
      document.getElementById("emailSetupBox").style.display = "block";
      statusEl.className = "email-status err";
      statusEl.innerText = "Paste and save your Google Apps Script Web App URL first.";
      return;
    }}
    if (!to || !to.includes("@")) {{
      statusEl.className = "email-status err";
      statusEl.innerText = "Enter a valid guest email address.";
      return;
    }}
    if (!q || !pat) return;

    btn.disabled = true;
    btn.innerText = "Sending...";
    statusEl.className = "email-status";
    statusEl.innerText = "";

    try {{
      const res = await fetch(quoteEmailUrl, {{
        method: "POST",
        body: JSON.stringify({{ pat, to, guestName, note, quote: q }})
      }});
      const data = await res.json().catch(() => ({{}}));
      if (!res.ok || !data.ok) {{
        throw new Error(data.error || `Failed to send email (${{res.status}})`);
      }}
      statusEl.className = "email-status ok";
      statusEl.innerText = `Sent to ${{to}} \u2713`;
      document.getElementById("quoteRecipientEmail").value = "";
      document.getElementById("quoteRecipientName").value = "";
      document.getElementById("quotePersonalNote").value = "";
    }} catch (err) {{
      statusEl.className = "email-status err";
      statusEl.innerText = "Error: " + err.message;
    }} finally {{
      btn.disabled = false;
      btn.innerText = "Send HTML Email";
    }}
  }}
  function handleCustomPctChange() {{
    const val = parseFloat(document.getElementById("customPctInput").value);
    if (isNaN(val) || val < 0 || val > 90) return;
    customPct = val;
    try {{ localStorage.setItem(CUSTOM_PCT_STORAGE_KEY, String(customPct)); }} catch (e) {{}}
    if (checkInDate && checkOutDate) calculateQuote();
  }}

  function parseLocal(dateStr) {{
    const [y, m, d] = dateStr.split('-').map(Number);
    return new Date(y, m - 1, d);
  }}
  function formatDisplayDate(dateStr) {{
    return parseLocal(dateStr).toLocaleDateString('en-US', {{ weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' }});
  }}
  function getPrevDateStr(dateStr) {{
    const dt = parseLocal(dateStr);
    dt.setDate(dt.getDate() - 1);
    return `${{dt.getFullYear()}}-${{String(dt.getMonth() + 1).padStart(2, '0')}}-${{String(dt.getDate()).padStart(2, '0')}}`;
  }}
  function getOpenWindowAfter(startDateStr) {{
    let curr = parseLocal(startDateStr), openNightsCount = 0, maxMinStayInWindow = 1;
    for (let i = 0; i < 60; i++) {{
      const k = `${{curr.getFullYear()}}-${{String(curr.getMonth() + 1).padStart(2, '0')}}-${{String(curr.getDate()).padStart(2, '0')}}`;
      const dayData = dataMap[k];
      if (!dayData || !dayData.available) {{
        return {{ openNightsCount, firstUnavailableDate: dayData ? k : null, maxMinStayInWindow }};
      }}
      const dMin = parseInt(dayData.min_stay, 10) || 1;
      if (dMin > maxMinStayInWindow) maxMinStayInWindow = dMin;
      openNightsCount++;
      curr.setDate(curr.getDate() + 1);
    }}
    return {{ openNightsCount, firstUnavailableDate: null, maxMinStayInWindow }};
  }}
  function validateCheckInSelection(dateStr) {{
    const checkInInfo = dataMap[dateStr];
    const reqMin = parseInt(checkInInfo.min_stay, 10) || 2;
    const winInfo = getOpenWindowAfter(dateStr);
    const quoteCard = document.getElementById("quoteCard");
    const quoteGrid = document.getElementById("quoteGrid");
    const errorBox = document.getElementById("quoteError");
    if (winInfo.openNightsCount < reqMin) {{
      quoteCard.style.display = "block";
      quoteGrid.style.display = "none";
      errorBox.style.display = "block";
      errorBox.innerText = `Only ${{winInfo.openNightsCount}} open night${{winInfo.openNightsCount === 1 ? '' : 's'}} available starting ${{formatDisplayDate(dateStr)}}, which is below the ${{reqMin}}-night minimum stay.`;
      return false;
    }}
    quoteCard.style.display = "none";
    return true;
  }}
  function handleDayClick(dateStr) {{
    const info = dataMap[dateStr];
    if (!info) return;
    if (!checkInDate || (checkInDate && checkOutDate)) {{
      if (!info.available) return;
      checkInDate = dateStr;
      checkOutDate = null;
      document.getElementById("promptText").innerText = "Now click a Check-Out date.";
      document.getElementById("clearBtn").style.display = "inline-block";
      validateCheckInSelection(checkInDate);
      renderCalendar();
      return;
    }}
    if (checkInDate && !checkOutDate) {{
      if (parseLocal(dateStr) <= parseLocal(checkInDate)) {{
        if (info.available) {{
          checkInDate = dateStr;
          document.getElementById("promptText").innerText = "Now click a Check-Out date.";
          validateCheckInSelection(checkInDate);
        }} else {{
          clearSelection();
        }}
        renderCalendar();
        return;
      }}
      checkOutDate = dateStr;
      document.getElementById("promptText").innerText = "";
      calculateQuote();
      renderCalendar();
    }}
  }}
  function clearSelection() {{
    checkInDate = null;
    checkOutDate = null;
    document.getElementById("promptText").innerText = "Click an available Check-In and Check-Out date to compare rates.";
    document.getElementById("clearBtn").style.display = "none";
    document.getElementById("quoteCard").style.display = "none";
    closeEmailQuote();
    latestQuoteData = null;
    renderCalendar();
  }}
  function calculateQuote() {{
    const startObj = parseLocal(checkInDate);
    const endObj = parseLocal(checkOutDate);
    let curr = new Date(startObj);
    let nights = 0, directSubtotal = 0, stdSubtotal = 0, customSubtotal = 0, hasBlocked = false;
    const checkInInfo = dataMap[checkInDate];
    let requiredMinStay = parseInt(checkInInfo.min_stay, 10) || 1;
    let maxMinStayDate = checkInDate;

    while (curr < endObj) {{
      const dKey = `${{curr.getFullYear()}}-${{String(curr.getMonth() + 1).padStart(2, '0')}}-${{String(curr.getDate()).padStart(2, '0')}}`;
      const dayData = dataMap[dKey];
      if (!dayData || !dayData.available) {{ hasBlocked = true; break; }}
      const dayMinStay = parseInt(dayData.min_stay, 10) || 1;
      if (dayMinStay > requiredMinStay) {{ requiredMinStay = dayMinStay; maxMinStayDate = dKey; }}
      const stdP = parseFloat(dayData.std_price) || 0;
      stdSubtotal += stdP;
      directSubtotal += calcDirectPrice(stdP);
      customSubtotal += calcCustomPrice(stdP);
      nights++;
      curr.setDate(curr.getDate() + 1);
    }}

    const quoteCard = document.getElementById("quoteCard");
    const quoteGrid = document.getElementById("quoteGrid");
    const errorBox = document.getElementById("quoteError");
    quoteCard.style.display = "block";

    if (hasBlocked) {{
      quoteGrid.style.display = "none";
      errorBox.style.display = "block";
      errorBox.innerText = "Selected range includes nights that are already unavailable. Please select an open date range.";
      return;
    }}
    if (nights < requiredMinStay) {{
      quoteGrid.style.display = "none";
      errorBox.style.display = "block";
      errorBox.innerText = maxMinStayDate === checkInDate
        ? `Minimum stay starting on ${{formatDisplayDate(checkInDate)}} is ${{requiredMinStay}} nights (you selected ${{nights}} night${{nights > 1 ? 's' : ''}}).`
        : `Minimum stay for your selected dates is ${{requiredMinStay}} nights because ${{formatDisplayDate(maxMinStayDate)}} requires a ${{requiredMinStay}}-night minimum stay (you selected ${{nights}} night${{nights > 1 ? 's' : ''}}).`;
      return;
    }}

    errorBox.style.display = "none";
    quoteGrid.style.display = "flex";
    const customTotal = customSubtotal + CLEANING_FEE;
    const directTotal = directSubtotal + CLEANING_FEE;
    const stdTotal = stdSubtotal + CLEANING_FEE;
    const directSavings = Math.max(0, stdTotal - directTotal);
    const customSavings = Math.max(0, stdTotal - customTotal);

    document.getElementById("quoteDetails").innerHTML = `<strong>${{formatDisplayDate(checkInDate)}} &mdash; ${{formatDisplayDate(checkOutDate)}}</strong> &middot; ${{nights}} ${{nights === 1 ? "Night" : "Nights"}} &middot; Includes $${{CLEANING_FEE}} cleaning fee`;
    document.getElementById("customTotal").innerText = `$${{customTotal.toLocaleString()}}`;
    document.getElementById("customSub").innerText = `$${{customSubtotal.toLocaleString()}} nightly + $${{CLEANING_FEE}} clean`;
    const customSavePill = document.getElementById("customSavePill");
    customSavePill.innerText = `Save $${{customSavings.toLocaleString()}} vs. Standard`;
    customSavePill.style.display = customSavings > 0 ? "inline-block" : "none";

    document.getElementById("directBoxLabel").innerText = `Direct Rate (${{formatPctLabel(activeDirectPct)}}% Off)`;
    document.getElementById("directTotal").innerText = `$${{directTotal.toLocaleString()}}`;
    document.getElementById("directSub").innerText = `$${{directSubtotal.toLocaleString()}} nightly + $${{CLEANING_FEE}} clean`;
    const directSavePill = document.getElementById("directSavePill");
    directSavePill.innerText = `Save $${{directSavings.toLocaleString()}} vs. Standard`;
    directSavePill.style.display = directSavings > 0 ? "inline-block" : "none";

    document.getElementById("stdTotal").innerText = `$${{stdTotal.toLocaleString()}}`;
    document.getElementById("stdSub").innerText = `$${{stdSubtotal.toLocaleString()}} nightly + $${{CLEANING_FEE}} clean`;

    latestQuoteData = {{
      nights,
      checkInDisplay: formatDisplayDate(checkInDate),
      checkOutDisplay: formatDisplayDate(checkOutDate),
      customPct,
      directPct: activeDirectPct,
      customSubtotal,
      customTotal,
      customSavings,
      directSubtotal,
      directTotal,
      directSavings,
      stdSubtotal,
      stdTotal
    }};
    if (document.getElementById("emailQuotePanel").style.display === "flex") {{
      const q = getTierQuote(activeEmailTier);
      if (q) document.getElementById("emailPanelTitle").innerText = `Email ${{q.label}} — $${{q.total.toLocaleString()}}`;
    }}
  }}
  function renderCalendar() {{
    const year = current.getFullYear(), month = current.getMonth();
    const monthNames = ["January","February","March","April","May","June","July","August","September","October","November","December"];
    document.getElementById("monthLabel").innerText = monthNames[month] + " " + year;
    document.getElementById("prevBtn").style.display = (year < minYear || (year === minYear && month <= minMonth)) ? "none" : "inline-block";

    const firstDay = new Date(year, month, 1).getDay();
    const daysInMonth = new Date(year, month + 1, 0).getDate();
    const grid = document.getElementById("daysGrid");
    grid.innerHTML = "";
    let currentMonthHolidays = [];

    let eligibleTurnaroundDate = null;
    if (checkInDate && !checkOutDate && dataMap[checkInDate]) {{
      const reqMin = parseInt(dataMap[checkInDate].min_stay, 10) || 2;
      const winInfo = getOpenWindowAfter(checkInDate);
      if (winInfo.openNightsCount >= Math.max(reqMin, winInfo.maxMinStayInWindow || reqMin)) {{
        eligibleTurnaroundDate = winInfo.firstUnavailableDate;
      }}
    }}

    for (let i = 0; i < firstDay; i++) {{
      const empty = document.createElement("div");
      empty.className = "day-cell empty";
      grid.appendChild(empty);
    }}

    for (let d = 1; d <= daysInMonth; d++) {{
      const cell = document.createElement("div");
      const dateStr = `${{year}}-${{String(month + 1).padStart(2, '0')}}-${{String(d).padStart(2, '0')}}`;
      const info = dataMap[dateStr];
      const prevInfo = dataMap[getPrevDateStr(dateStr)];
      const holidayName = (info && info.holiday) ? info.holiday : (holidayCatalog[dateStr] || "");
      let contentHtml = "", starHtml = "";

      if (holidayName) {{
        starHtml = `<span class="holiday-star" title="${{holidayName}}">★</span>`;
        currentMonthHolidays.push({{ day: d, name: holidayName }});
      }}

      const isCheckIn = (dateStr === checkInDate), isCheckOut = (dateStr === checkOutDate);
      const isInRange = (checkInDate && checkOutDate) && (parseLocal(dateStr) > parseLocal(checkInDate) && parseLocal(dateStr) < parseLocal(checkOutDate));

      if (!info) {{
        cell.className = "day-cell empty";
      }} else if (!info.available) {{
        cell.className = "day-cell unavail";
        if (prevInfo && prevInfo.available) cell.classList.add("turnaround-checkin-booked");
        else if (!prevInfo) cell.classList.add("turnaround-past-booked");
        if (dateStr === eligibleTurnaroundDate) {{
          cell.classList.add("checkout-eligible");
          cell.onclick = () => handleDayClick(dateStr);
        }}
        if (isCheckOut) {{
          cell.classList.add("selected-endpoint");
          contentHtml = `<div class="day-content"><span class="endpoint-badge">CHECK-OUT</span></div>`;
        }}
      }} else {{
        cell.className = "day-cell avail";
        cell.onclick = () => handleDayClick(dateStr);
        if (prevInfo && !prevInfo.available) cell.classList.add("turnaround-checkout-avail");
        let subLabel = `<span class="min-stay">${{info.min_stay}} Night Min</span>`;
        if (isCheckIn) {{ cell.classList.add("selected-endpoint"); subLabel = `<span class="endpoint-badge">CHECK-IN</span>`; }}
        else if (isCheckOut) {{ cell.classList.add("selected-endpoint"); subLabel = `<span class="endpoint-badge">CHECK-OUT</span>`; }}
        else if (isInRange) {{ cell.classList.add("in-range"); }}
        const directPrice = calcDirectPrice(info.std_price);
        contentHtml = `<div class="day-content"><span class="price-line price-direct">$${{directPrice}}</span><span class="price-line price-standard">$${{info.std_price}}</span>${{subLabel}}</div>`;
      }}
      cell.innerHTML = `<div class="day-top">${{starHtml}}<span class="day-num">${{d}}</span></div>${{contentHtml}}`;
      grid.appendChild(cell);
    }}

    const trailingEmpty = (7 - ((firstDay + daysInMonth) % 7)) % 7;
    for (let i = 0; i < trailingEmpty; i++) {{
      const empty = document.createElement("div");
      empty.className = "day-cell empty";
      grid.appendChild(empty);
    }}

    const holidayContainer = document.getElementById("monthlyHolidays");
    if (currentMonthHolidays.length > 0) {{
      holidayContainer.innerHTML = `<div class="holiday-list-title">${{monthNames[month]}} Holidays</div><ul class="holiday-list">${{currentMonthHolidays.map(h => `<li class="holiday-item"><span style="color:var(--star-color);">★</span> ${{monthNames[month]}} ${{h.day}}: ${{h.name}}</li>`).join("")}}</ul>`;
      holidayContainer.style.display = "block";
    }} else {{
      holidayContainer.style.display = "none";
    }}
  }}
  function changeMonth(delta) {{
    const nextDate = new Date(current.getFullYear(), current.getMonth() + delta, 1);
    if (nextDate.getFullYear() < minYear || (nextDate.getFullYear() === minYear && nextDate.getMonth() < minMonth)) return;
    current = nextDate;
    renderCalendar();
  }}
  function goToday() {{ current = new Date(minYear, minMonth, 1); renderCalendar(); }}
  function signOut() {{
    try {{
      localStorage.removeItem("mc_admin_user");
      localStorage.removeItem("mc_admin_pass");
      localStorage.removeItem("mc_admin_pat");
    }} catch (e) {{}}
    window.location.href = "direct_reservations.html";
  }}
  updateDiscountBarState();
  renderCalendar();
  loadPricingSettingsFromGitHub();
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# Main Execution Pipeline
# ---------------------------------------------------------------------------
def main():
    logger.info("=== Starting PriceLabs + Airbnb/Vrbo iCal + Direct Bookings Sync ===")
    os.makedirs(PUBLIC_DIR, exist_ok=True)

    direct_discount_pct = load_pricing_settings(PRICING_SETTINGS_FILE)
    pct_label = int(direct_discount_pct) if direct_discount_pct == int(direct_discount_pct) else round(direct_discount_pct, 2)

    _, raw_manual_blocks = load_manual_bookings(MANUAL_BOOKINGS_FILE)

    airbnb_extractor = AirbnbICalExtractor(ical_url=AIRBNB_ICAL_URL)
    _, raw_airbnb_blocks = airbnb_extractor.fetch_ical_data()

    vrbo_extractor = VrboICalExtractor(ical_url=VRBO_ICAL_URL)
    _, raw_vrbo_blocks = vrbo_extractor.fetch_ical_data()

    raw_overrides = load_reservation_overrides(RESERVATION_OVERRIDES_FILE)
    manual_blocks, airbnb_event_blocks, vrbo_event_blocks, ota_extension_ics_blocks, echo_pairs = cleanup_and_apply_overrides(
        raw_manual_blocks,
        raw_airbnb_blocks,
        raw_vrbo_blocks,
        raw_overrides,
        airbnb_fetch_ok=airbnb_extractor.last_fetch_ok,
        vrbo_fetch_ok=vrbo_extractor.last_fetch_ok,
        overrides_filepath=RESERVATION_OVERRIDES_FILE,
    )

    save_ical_links(AIRBNB_ICAL_URL, VRBO_ICAL_URL, ICAL_LINKS_FILE)

    save_reservations_snapshot(
        raw_manual_blocks,
        raw_airbnb_blocks,
        raw_vrbo_blocks,
        airbnb_fetch_ok=airbnb_extractor.last_fetch_ok,
        vrbo_fetch_ok=vrbo_extractor.last_fetch_ok,
        echo_pairs=echo_pairs,
        filepath=RESERVATIONS_SNAPSHOT_FILE,
    )

    ics_export_blocks = sorted(manual_blocks + ota_extension_ics_blocks, key=lambda x: (x["start"], x["end"]))
    direct_ics = build_direct_bookings_ics(ics_export_blocks)
    with open(OUTPUT_DIRECT_BOOKINGS_ICS, "w", encoding="utf-8") as f:
        f.write(direct_ics)

    manual_blocked_dates = _expand_blocks_to_dates(manual_blocks)
    airbnb_blocked_dates = _expand_blocks_to_dates(airbnb_event_blocks)
    vrbo_blocked_dates = _expand_blocks_to_dates(vrbo_event_blocks)

    all_external_blocked = airbnb_blocked_dates.union(vrbo_blocked_dates).union(manual_blocked_dates)
    ota_event_blocks = sorted(airbnb_event_blocks + vrbo_event_blocks, key=lambda x: (x["start"], x["end"]))
    combined_event_blocks = merge_airbnb_and_manual_blocks(
        ota_event_blocks, manual_blocks, manual_blocked_dates
    )

    extractor = PriceLabsExtractor(
        api_key=PRICELABS_API_KEY,
        listing_id=PRICELABS_LISTING_ID,
        pms=PRICELABS_PMS_NAME,
        external_blocked=all_external_blocked,
        discount_pct=direct_discount_pct
    )
    standard_records, discounted_records, raw_booked_dates = extractor.fetch_pricing()

    std_builder = ICSCalendarBuilder(calendar_name="PriceLabs")
    with open(OUTPUT_STANDARD_FILENAME, "w", encoding="utf-8") as f:
        f.write(std_builder.build_ics(standard_records, uid_prefix="pricelabs-std"))

    disc_builder = ICSCalendarBuilder(calendar_name="PriceLabs Discounted")
    with open(OUTPUT_DISCOUNTED_FILENAME, "w", encoding="utf-8") as f:
        f.write(disc_builder.build_ics(discounted_records, uid_prefix="pricelabs-disc"))

    std_html_builder = HTMLCalendarBuilder(title="Mammoth Charm - Rates & Availability")
    with open(OUTPUT_STANDARD_HTML, "w", encoding="utf-8") as f:
        f.write(std_html_builder.build_html(standard_records))

    disc_html_builder = HTMLCalendarBuilder(title=f"Mammoth Charm - Direct Rates ({pct_label}% Off)")
    with open(OUTPUT_DISCOUNTED_HTML, "w", encoding="utf-8") as f:
        f.write(disc_html_builder.build_html(discounted_records))

    cleaner_html_builder = CleanerCalendarBuilder(title="Cleaning Schedule")
    with open(OUTPUT_CLEANER_HTML, "w", encoding="utf-8") as f:
        f.write(cleaner_html_builder.build_html(combined_event_blocks, raw_booked_dates))

    reservations_html_builder = AllBookingsCalendarBuilder(title="Reservations | Mammoth Charm")
    with open(OUTPUT_RESERVATIONS_HTML, "w", encoding="utf-8") as f:
        f.write(reservations_html_builder.build_html(combined_event_blocks))

    pricing_html_builder = CombinedPricingCalendarBuilder(title="Pricing | Mammoth Charm")
    with open(OUTPUT_PRICING_HTML, "w", encoding="utf-8") as f:
        f.write(pricing_html_builder.build_html(standard_records, discounted_records, direct_discount_pct=direct_discount_pct))

    logger.info("=== All Guest, Cleaner, Reservations, Pricing & Direct Reservation Calendars Synced Successfully ===")


if __name__ == "__main__":
    main()
