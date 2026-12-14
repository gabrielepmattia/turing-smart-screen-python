# SPDX-License-Identifier: GPL-3.0-or-later
#
# brightness.py: the display brightness, fixed or following the sun.
#
# With BRIGHTNESS_FOLLOW_SUN: true in the display section, BRIGHTNESS is the
# daytime brightness and BRIGHTNESS_NIGHT the night one. The display moves from
# one to the other while the sun crosses the horizon, from 6 degrees above it to
# 6 degrees below (the end of civil twilight): about an hour at mid latitudes,
# a little more in winter. The place is WEATHER_LATITUDE / WEATHER_LONGITUDE of
# the config section. The position of the sun is computed here, with NOAA's
# approximation (within a few minutes of the real sunrise and sunset): no
# network, no extra package.
#
# These keys are read again from the configuration file when it changes, so a
# new brightness shows within seconds, without restarting the program. Every
# other key still needs a restart.

import math
import os
from datetime import datetime, timezone
from typing import Optional

import library.config as config
from library.log import logger

# Sun elevation, in degrees: full daytime brightness above the first, full
# night brightness below the second, in between a gradual change.
DAY_ABOVE = 6.0
NIGHT_BELOW = -6.0


def _load(config_data) -> dict:
    """The brightness settings of a configuration, checked: ValueError if wrong."""
    display = config_data.get("display") or {}
    place = config_data.get("config") or {}
    day = int(display["BRIGHTNESS"])
    night = display.get("BRIGHTNESS_NIGHT")
    night = day if night in (None, "") else int(night)
    for level in (day, night):
        if not 0 <= level <= 100:
            raise ValueError("brightness %d is not within 0-100" % level)
    follow = display.get("BRIGHTNESS_FOLLOW_SUN", False) is True
    latitude = float(place.get("WEATHER_LATITUDE") or 0)
    longitude = float(place.get("WEATHER_LONGITUDE") or 0)
    if follow and not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("WEATHER_LATITUDE / WEATHER_LONGITUDE out of range")
    return {"day": day, "night": night, "follow": follow,
            "latitude": latitude, "longitude": longitude}


def describe(settings: dict) -> str:
    if not settings["follow"]:
        return "%d%%" % settings["day"]
    return "follows the sun at %.2f, %.2f: %d%% by day, %d%% by night" % (
        settings["latitude"], settings["longitude"], settings["day"], settings["night"])


def sun_elevation(when: datetime, latitude: float, longitude: float) -> float:
    """Elevation of the sun above the horizon, in degrees (NOAA's approximation,
    no refraction)."""
    utc = when.astimezone(timezone.utc)
    hours = utc.hour + utc.minute / 60 + utc.second / 3600
    # Fractional year, in radians
    g = 2 * math.pi / 365 * (utc.timetuple().tm_yday - 1 + (hours - 12) / 24)
    # Equation of time, in minutes, and declination of the sun, in radians
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                       - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
            - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
            - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    solar_minutes = hours * 60 + eqtime + 4 * longitude
    hour_angle = math.radians(solar_minutes / 4 - 180)
    lat = math.radians(latitude)
    cos_zenith = (math.sin(lat) * math.sin(decl)
                  + math.cos(lat) * math.cos(decl) * math.cos(hour_angle))
    return 90 - math.degrees(math.acos(max(-1.0, min(1.0, cos_zenith))))


def level(settings: dict, when: Optional[datetime] = None) -> int:
    """The brightness the display should have at `when` (now by default)."""
    day, night = settings["day"], settings["night"]
    if not settings["follow"] or day == night:
        return day
    elevation = sun_elevation(when or datetime.now(timezone.utc),
                              settings["latitude"], settings["longitude"])
    t = min(1.0, max(0.0, (elevation - NIGHT_BELOW) / (DAY_ABOVE - NIGHT_BELOW)))
    if day > 0 and night > 0:
        # By ratios, as the eye sees brightness: from 1% to 20% it takes as long
        # to go from 1 to 4 as from 5 to 20, instead of rushing the dim end.
        return round(night * (day / night) ** t)
    return round(night + (day - night) * t)


try:
    _settings = _load(config.CONFIG_DATA)
except (KeyError, TypeError, ValueError) as e:
    logger.error("Brightness settings: %s, using BRIGHTNESS only" % e)
    _settings = {"day": config.CONFIG_DATA["display"]["BRIGHTNESS"], "night": 0, "follow": False,
                 "latitude": 0.0, "longitude": 0.0}


def _mtime():
    try:
        return os.stat(config.CONFIG_PATH).st_mtime_ns
    except OSError:
        return None


_seen = _mtime()   # the configuration file _settings comes from
_sent = None       # the last level sent to the display
_lit = False       # whether the display is on: no brightness for a display turned off


def current() -> int:
    """For display.turn_on: the level to light the display with, now."""
    global _sent, _lit
    _sent = level(_settings)
    _lit = True
    logger.info("Brightness %s, now %d%%" % (describe(_settings), _sent))
    return _sent


def turned_off():
    global _lit
    _lit = False


def _reload():
    """Read the brightness keys again if the configuration file changed."""
    global _seen, _settings
    seen = _mtime()
    if seen is None or seen == _seen:
        return
    _seen = seen
    try:
        settings = _load(config.load_yaml(config.CONFIG_PATH))
    except Exception as e:
        logger.warning("Configuration changed, brightness keys not reloaded: %s" % e)
        return
    if settings != _settings:
        _settings = settings
        logger.info("Brightness changed in the configuration: %s" % describe(settings))


def update(lcd):
    """Periodic job: queue a new brightness when the sun or the configuration
    asks for one. Through the update queue, not directly: on some revisions
    SetBrightness writes to the serial port at once, and from this thread its
    bytes could land in the middle of a picture being sent."""
    global _sent
    _reload()
    if not _lit:
        return
    target = level(_settings)
    if target != _sent:
        logger.info("Brightness %d%%" % target)
        _sent = target
        config.update_queue.put((lcd.SetBrightness, [target]))
