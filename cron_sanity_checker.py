#!/usr/bin/env python3
"""
cron_sanity_checker.py — catches broken/misleading cron schedules before they
bite you in production.

Zero dependencies (stdlib only), no network calls, works entirely offline.

What it catches that a plain crontab -e syntax check won't:
  - Impossible dates: day-of-month values that never occur in the given
    month(s) (e.g. "30" in February, "31" in April/June/Sept/Nov).
  - Field values out of range (minute 60, hour 24, month 13, dow 8, etc.)
  - Backwards ranges (e.g. "10-5" in a field where wraparound isn't valid).
  - Step-of-zero typos ("*/0") which some cron implementations silently
    treat as "*" (i.e. every unit) — almost never what was intended.
  - The classic "day-of-month AND day-of-week both restricted" gotcha:
    POSIX cron treats these fields as OR'd together when both are restricted,
    which surprises most people expecting AND semantics.
  - Two or more jobs in the same crontab that fire at literally the same
    minute (a common cause of resource contention / silent races) — flagged
    as an overlap warning, not an error.
  - Jobs that will *never* fire (contradictory day-of-month / month combo,
    e.g. "0 0 31 4 *" — April never has a 31st), and partly-dead combinations
    in an explicit month list (warning), e.g. "0 0 31 1,4 *".

Usage:
    ./cron_sanity_checker.py "*/5 * * * *"
    ./cron_sanity_checker.py --file /etc/crontab
    ./cron_sanity_checker.py --file mycrontab --show-next 5
    ./cron_sanity_checker.py "@weekly backup.sh" --show-next 3 --from "2026-01-01 00:00"

Schedule macros (@yearly/@annually/@monthly/@weekly/@daily/@midnight/@hourly) are
expanded and checked; @reboot lines and VAR=value lines are skipped.

Exit codes (shared CLI contract, docs/CLI-CONTRACT.md): 0 = no errors (warnings still
possible), 1 = at least one error found (or no job lines), 2 = usage error (no input,
unreadable --file, bad --from), 3 = unexpected runtime error. --json prints one object with
schema_version, tool, version and exit_code; --quiet prints nothing on stdout.
"""

__version__ = "1.4.0"

import argparse
import calendar
import datetime
import json
import os
import re
import sys

FIELD_SPECS = [
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day-of-month", 1, 31),
    ("month", 1, 12),
    ("day-of-week", 0, 7),  # 0 and 7 both mean Sunday
]

MONTH_ALIASES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
DOW_ALIASES = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}

DAYS_IN_MONTH_MAX = {
    1: 31, 2: 29, 3: 31, 4: 30, 5: 31, 6: 30,
    7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31,
}  # Feb uses 29 to allow for leap years; still flags 30/31 as impossible.


MACROS = {
    "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *", "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0", "@daily": "0 0 * * *", "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}


class CronFieldError(ValueError):
    pass


def day_field_restricted(raw):
    """Vixie cron / cronie semantics: a day-of-month or day-of-week field counts as
    restricted unless its first character is '*' (so '*/2' is NOT restricted). When both
    day fields are restricted, a day matches if EITHER matches; otherwise both must match."""
    return not raw.strip().startswith("*")


def day_matches(dom, dow, expanded, dom_restricted, dow_restricted):
    dom_match = dom in expanded["day-of-month"]
    dow_match = dow in expanded["day-of-week"]
    if dom_restricted and dow_restricted:
        return dom_match or dow_match
    return dom_match and dow_match


def normalize_token(tok, aliases):
    low = tok.lower()
    for name, val in aliases.items():
        low = low.replace(name, str(val))
    return low


def parse_field(raw, field_name, lo, hi, warnings, errors):
    """Return a sorted set of ints this field expands to, plus flag issues."""
    aliases = MONTH_ALIASES if field_name == "month" else (
        DOW_ALIASES if field_name == "day-of-week" else {})
    raw_norm = normalize_token(raw, aliases)
    values = set()

    for part in raw_norm.split(","):
        part = part.strip()
        if not part:
            errors.append(f"{field_name}: empty sub-field in '{raw}'")
            continue

        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            try:
                step = int(step_s)
            except ValueError:
                errors.append(f"{field_name}: non-numeric step '{step_s}' in '{part}'")
                continue
            if step == 0:
                errors.append(
                    f"{field_name}: step-of-zero '{part}' — likely a typo; "
                    f"many cron daemons treat '*/0' as '*' (every unit), silently "
                    f"changing your intended schedule")
                step = 1
            elif step < 0:
                errors.append(f"{field_name}: negative step '{step}' in '{part}'")
                step = abs(step)
        else:
            base = part

        if base == "*":
            rng = range(lo, hi + 1)
        elif "-" in base:
            try:
                a_s, b_s = base.split("-", 1)
                a, b = int(a_s), int(b_s)
            except ValueError:
                errors.append(f"{field_name}: malformed range '{base}'")
                continue
            if a > b:
                errors.append(
                    f"{field_name}: backwards range '{base}' (start {a} > end {b}) — "
                    f"cron does not support wraparound ranges here; did you mean "
                    f"'{b}-{a}'?")
                continue
            rng = range(a, b + 1)
        else:
            try:
                v = int(base)
            except ValueError:
                errors.append(f"{field_name}: non-numeric value '{base}'")
                continue
            rng = range(v, v + 1)

        for v in rng:
            vv = v
            if field_name == "day-of-week" and vv == 7:
                vv = 0  # normalize Sunday
            if vv < lo or vv > hi:
                errors.append(
                    f"{field_name}: value {v} out of range [{lo}-{hi}] in '{raw}'")
                continue
            values.add(vv)

    return values


def expand_field_with_step(raw, field_name, lo, hi, errors):
    """Full expansion honoring steps applied to ranges/wildcards/lists."""
    aliases = MONTH_ALIASES if field_name == "month" else (
        DOW_ALIASES if field_name == "day-of-week" else {})
    raw_norm = normalize_token(raw, aliases)
    result = set()

    for part in raw_norm.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        base = part
        if "/" in part:
            base, step_s = part.split("/", 1)
            try:
                step = int(step_s)
            except ValueError:
                continue
            if step <= 0:
                step = 1

        if base == "*":
            a, b = lo, hi
        elif "-" in base:
            try:
                a_s, b_s = base.split("-", 1)
                a, b = int(a_s), int(b_s)
            except ValueError:
                continue
            if a > b:
                continue
        else:
            try:
                a = b = int(base)
            except ValueError:
                continue
            if "/" in part:
                b = hi  # Vixie cron/cronie: "5/15" means "5-max/15"

        v = a
        while v <= b:
            vv = v
            if field_name == "day-of-week" and vv == 7:
                vv = 0
            if lo <= vv <= hi:
                result.add(vv)
            v += step

    return result


# a sixth field made only of schedule characters or month/weekday names is a time field somebody put after the
# five real ones (Quartz "0 */5 * * * *", year-last "0 0 1 1 * 2027"), not a command
SIXTH_FIELD_RE = re.compile(
    r"^(?:[0-9*/,?-]+|(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|sun|mon|tue|wed|thu|fri|sat)"
    r"(?:[-,](?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|sun|mon|tue|wed|thu|fri|sat))*))$", re.I)


def analyze_line(raw_line, line_no, results):
    """Analyze a single cron schedule line. Returns dict with parsed info."""
    stripped = raw_line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    # Skip env var assignment lines (FOO=bar) and crontab-file user field
    # handling is intentionally left to the caller (see --file logic below).
    if "=" in stripped.split()[0] and not stripped.split()[0][0].isdigit() \
            and stripped.split()[0] not in ("*",):
        return None

    if stripped.startswith("@"):
        macro, _, command = stripped.partition(" ")
        macro = macro.lower()
        if macro == "@reboot":
            return None  # runs at boot, has no schedule to check
        if macro not in MACROS:
            results["errors"].append(
                f"line {line_no}: unknown schedule macro '{macro}' (valid: "
                f"{', '.join(sorted(MACROS))}, @reboot)")
            return None
        if not command.strip():
            results["errors"].append(f"line {line_no}: '{macro}' has no command")
            return None
        stripped = MACROS[macro] + " " + command.strip()

    tokens = stripped.split(None, 5)
    if len(tokens) < 6:
        results["errors"].append(
            f"line {line_no}: expected 5 schedule fields + command, got "
            f"{len(tokens)} token(s): '{stripped}'")
        return None

    fields = tokens[:5]
    command = tokens[5]
    errors = []
    warnings = []
    sixth = command.split(None, 1)[0]
    if SIXTH_FIELD_RE.match(sixth):
        warnings.append(
            f"line {line_no}: the sixth field '{sixth}' looks like a schedule field, not a command. Cron has "
            f"exactly five time fields (minute hour day-of-month month day-of-week) and then the command; "
            f"seconds-first or year-last six-field schedules (Quartz, Spring) are not cron syntax, so this "
            f"line runs the command '{command}'")

    expanded = {}
    for (name, lo, hi), raw in zip(FIELD_SPECS, fields):
        # error-collection pass (range/step sanity)
        parse_field(raw, name, lo, hi, warnings, errors)
        expanded[name] = expand_field_with_step(raw, name, lo, hi, errors)

    dom_raw, month_raw, dow_raw = fields[2], fields[3], fields[4]
    dom_restricted = day_field_restricted(dom_raw)
    dow_restricted = day_field_restricted(dow_raw)

    if dom_restricted and dow_restricted:
        warnings.append(
            f"line {line_no}: both day-of-month ('{dom_raw}') and day-of-week "
            f"('{dow_raw}') are restricted — POSIX cron OR's these together "
            f"(fires if EITHER matches), not AND. If you expected AND "
            f"semantics, this job will fire more often than intended.")

    # Impossible dates. A day-of-month that doesn't exist in a month is only an
    # error when the job can then NEVER fire; "31 * *" (every month that has a
    # 31st) is a normal schedule. Partial dead combinations in an explicit month
    # list are warnings. With day-of-week also restricted cron ORs the two, so
    # the job still fires on matching weekdays.
    doms = expanded.get("day-of-month", set())
    months = expanded.get("month", set())
    month_restricted = month_raw.strip() != "*"
    if doms and months and dom_restricted:
        def name(m):
            return [k for k, v in MONTH_ALIASES.items() if v == m][0].capitalize()
        dead = {m: sorted(d for d in doms if d > DAYS_IN_MONTH_MAX.get(m, 31)) for m in sorted(months)}
        live_months = [m for m in months if len(dead[m]) < len(doms)]
        if not live_months:
            combos = ", ".join(name(m) for m in sorted(months))
            msg = (f"line {line_no}: day-of-month {sorted(doms)} can never occur in "
                   f"{combos} — this job will never fire on a day-of-month match")
            if dow_restricted:
                warnings.append(msg + " (it still fires on its day-of-week values, because "
                                      "cron ORs the two day fields)")
            else:
                errors.append(msg.replace("this job will never fire on a day-of-month match",
                                          "this job will never fire"))
        elif month_restricted:
            for m in sorted(months):
                if dead[m]:
                    warnings.append(
                        f"line {line_no}: day-of-month {dead[m]} can never occur in {name(m)} "
                        f"(month #{m}) — that month/day combination never fires")
        if not dow_restricted and doms == {29} and months <= {2}:
            warnings.append(f"line {line_no}: February 29th only exists in leap years — "
                            f"this job fires once every four years")

    if any(errors):
        # field errors carry the crontab line, like every other finding
        results["errors"].extend(e if e.startswith("line ") else f"line {line_no}: {e}" for e in errors)
    if warnings:
        results["warnings"].extend(warnings)

    return {
        "line_no": line_no,
        "fields": fields,
        "command": command,
        "expanded": expanded,
        "has_errors": bool(errors),
    }


def compute_overlaps(jobs, results):
    """Warn if two+ distinct jobs share an identical (minute,hour,dom,month,dow)
    expansion intersection that is non-empty and non-trivial, indicating they
    could fire at the same wall-clock minute."""
    def fire_days(job):
        # every (month, day, weekday) the job fires on; each valid month/day falls on every
        # weekday in some year, so two jobs share a day iff these sets intersect
        if "fire_days" not in job:
            exp, f = job["expanded"], job["fields"]
            r_dom, r_dow = day_field_restricted(f[2]), day_field_restricted(f[4])
            job["fire_days"] = {(mo, d, w) for mo in exp["month"] for d in range(1, DAYS_IN_MONTH_MAX[mo] + 1)
                                for w in range(7) if day_matches(d, w, exp, r_dom, r_dow)}
        return job["fire_days"]

    def could_fire_same_minute(a, b):
        for name in ("minute", "hour"):
            if a["expanded"][name].isdisjoint(b["expanded"][name]):
                return False
        return not fire_days(a).isdisjoint(fire_days(b))

    n = len(jobs)
    for i in range(n):
        for j in range(i + 1, n):
            a, b = jobs[i], jobs[j]
            if a["has_errors"] or b["has_errors"]:
                continue
            if a.get("tz") != b.get("tz"):
                continue  # same wall-clock fields in different zones are different instants
            if could_fire_same_minute(a, b):
                results["warnings"].append(
                    f"lines {a['line_no']} and {b['line_no']}: schedules overlap "
                    f"(can fire in the same minute) — '{a['command']}' vs "
                    f"'{b['command']}'. Consider staggering if they compete for "
                    f"the same resource.")


HORIZON_YEARS = 30  # > 28, the cycle after which dates fall on the same weekdays again


def next_n_runs(fields, n, start=None):
    """Next n run times after start (default: now), stdlib only. Walks day by day
    (minutes/hours only on matching days), so even a yearly or leap-day job is
    found quickly. Searches HORIZON_YEARS ahead."""
    expanded = {}
    for (name, lo, hi), raw in zip(FIELD_SPECS, fields):
        expanded[name] = expand_field_with_step(raw, name, lo, hi, [])

    dom_restricted = day_field_restricted(fields[2])
    dow_restricted = day_field_restricted(fields[4])
    minutes = sorted(expanded["minute"])
    hours = sorted(expanded["hour"])

    now = start or datetime.datetime.now().replace(second=0, microsecond=0)
    first = now + datetime.timedelta(minutes=1)
    day = first.date()
    last_day = day + datetime.timedelta(days=366 * HORIZON_YEARS)
    found = []

    while day < last_day and len(found) < n:
        dow = day.isoweekday() % 7  # Sunday=0 .. Saturday=6
        day_ok = day_matches(day.day, dow, expanded, dom_restricted, dow_restricted)

        if day_ok and day.month in expanded["month"]:
            for hr in hours:
                for mi in minutes:
                    t = datetime.datetime(day.year, day.month, day.day, hr, mi)
                    if t >= first:
                        found.append(t)
                        if len(found) == n:
                            return found
        day += datetime.timedelta(days=1)

    return found


# --------------------------------------------------------------------------- plain-English description

DOW_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June", "July", "August",
               "September", "October", "November", "December"]


def _ordinal(n):
    return "%d%s" % (n, "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th"))


def _runs(values):
    """[1,2,3,5] -> [(1,3),(5,5)]"""
    out = []
    for v in sorted(values):
        if out and v == out[-1][1] + 1:
            out[-1] = (out[-1][0], v)
        else:
            out.append((v, v))
    return out


def _list(values, name=str, through=" through "):
    parts = []
    for a, b in _runs(values):
        if a == b:
            parts.append(name(a))
        elif b == a + 1:
            parts += [name(a), name(b)]
        else:
            parts.append(name(a) + through + name(b))
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _step_of(raw, lo, hi):
    """'*/15', '0/15' or '0-59/15' -> 15 (a step over the whole field); else None
    ('0-30/15' only covers part of the hour, so it is described by its values)."""
    if "," in raw or "/" not in raw:
        return None
    base, step = raw.split("/", 1)
    if base in ("*", str(lo), "%d-%d" % (lo, hi)):
        try:
            return int(step)
        except ValueError:
            return None
    return None


def describe(fields):
    """Plain-English description of a 5-field schedule, crontab.guru style."""
    exp = {name: expand_field_with_step(raw, name, lo, hi, []) for (name, lo, hi), raw in zip(FIELD_SPECS, fields)}
    if not all(exp.values()):
        return None  # unparseable field: nothing sensible to say
    m_raw, h_raw, dom_raw, mon_raw, dow_raw = [f.strip() for f in fields]
    minutes, hours = sorted(exp["minute"]), sorted(exp["hour"])

    if m_raw == "*" and h_raw == "*":
        when = "every minute"
    elif m_raw == "*":
        when = "every minute during hour " + _list(hours, lambda h: "%02d:00" % h)
    elif h_raw == "*":
        step = _step_of(m_raw, 0, 59)
        if step:
            when = "every %d minutes" % step if step > 1 else "every minute"
        elif minutes == [0]:
            when = "every hour, on the hour"
        else:
            when = "at minute " + _list(minutes) + " past every hour"
    elif len(minutes) * len(hours) <= 6:
        when = "at " + _list([h * 60 + m for h in hours for m in minutes],
                             lambda t: "%02d:%02d" % divmod(t, 60), through=" through ")
    else:
        step = _step_of(m_raw, 0, 59)
        mins = ("every %d minutes" % step) if step else ("at minute " + _list(minutes))
        hstep = _step_of(h_raw, 0, 23)
        hrs = ("every %d hours" % hstep) if hstep else ("past hour " + _list(hours))
        when = "%s %s" % (mins, hrs)

    days = []
    if dom_raw != "*":
        days.append("on the " + _list(exp["day-of-month"], _ordinal) + " of the month")
    if dow_raw != "*":
        days.append("on " + _list(exp["day-of-week"], lambda d: DOW_NAMES[d]))
    # cron ORs the day fields only when neither starts with '*' (e.g. '*/2' ANDs)
    joiner = " or " if day_field_restricted(dom_raw) and day_field_restricted(dow_raw) else " and only "
    text = when + (" " + joiner.join(days) if days else "")
    if mon_raw != "*":
        text += " in " + _list(exp["month"], lambda m: MONTH_NAMES[m])
    return text[0].upper() + text[1:]


# --------------------------------------------------------------------------- systemd OnCalendar

ONCALENDAR_SHORTHANDS = {
    "minutely": "*-*-* *:*:00", "hourly": "*-*-* *:00:00", "daily": "*-*-* 00:00:00",
    "monthly": "*-*-01 00:00:00", "weekly": "Mon *-*-* 00:00:00", "yearly": "*-01-01 00:00:00",
    "annually": "*-01-01 00:00:00", "quarterly": "*-01,04,07,10-01 00:00:00",
    "semiannually": "*-01,07-01 00:00:00",
}
SD_DOW = {"mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6, "sun": 0}


SD_MAX = {"minute": 59, "hour": 23, "day": 31, "month": 12}


def _sd_component(part, what):
    """systemd list/range/step syntax ('1,3', '1..5', '*/15', '0/15') -> cron syntax."""
    out = []
    for item in part.split(","):
        if item.startswith("*") and "/" in item:
            out.append("*/" + item.split("/", 1)[1])
        elif "/" in item:
            base, step = item.split("/", 1)
            out.append("%d-%d/%d" % (int(base), SD_MAX[what], int(step)))
        elif ".." in item:
            a, b = item.split("..", 1)
            out.append("%d-%d" % (int(a), int(b)))
        elif item == "*":
            out.append("*")
        else:
            if "~" in item:
                raise CronFieldError("'~' (last day of month) in OnCalendar %s has no cron equivalent" % what)
            out.append(str(int(item)))
    return ",".join(out)


def oncalendar_to_cron(spec):
    """Translate a systemd OnCalendar= expression into the equivalent 5-field cron schedule.
    Raises CronFieldError for parts cron can't express (seconds other than 0, years, '~')."""
    s = " ".join(spec.strip().split())
    low = s.lower()
    if low in ONCALENDAR_SHORTHANDS:
        s = ONCALENDAR_SHORTHANDS[low]
    tokens = s.split(" ")
    dow = "*"
    if tokens and tokens[0][:1].isalpha():
        names = []
        for item in tokens.pop(0).split(","):
            ends = item.split("..")
            vals = [SD_DOW.get(e[:3].lower()) for e in ends]
            if None in vals:
                raise CronFieldError("unknown OnCalendar weekday '%s'" % item)
            names.append("%d-%d" % tuple(vals) if len(vals) == 2 else str(vals[0]))
        dow = ",".join(names)
    date, time_ = "*-*-*", "00:00:00"
    for t in tokens:
        if ":" in t:
            time_ = t
        elif "-" in t:
            date = t
        elif t:
            raise CronFieldError("can't parse OnCalendar part '%s'" % t)
    d = date.split("-")
    if len(d) == 2:
        d = ["*"] + d
    if len(d) != 3:
        raise CronFieldError("OnCalendar date must look like [YYYY-]MM-DD, got '%s'" % date)
    if d[0] != "*":
        raise CronFieldError("OnCalendar year '%s' has no cron equivalent" % d[0])
    tm = time_.split(":")
    if len(tm) == 2:
        tm.append("00")
    if len(tm) != 3:
        raise CronFieldError("OnCalendar time must look like HH:MM[:SS], got '%s'" % time_)
    if tm[2] not in ("00", "0"):
        raise CronFieldError("OnCalendar seconds '%s' can't be expressed in cron (minute resolution)" % tm[2])
    try:
        fields = [_sd_component(tm[1], "minute"), _sd_component(tm[0], "hour"), _sd_component(d[2], "day"),
                  _sd_component(d[1], "month"), dow]
    except ValueError as e:
        raise CronFieldError("can't parse OnCalendar '%s': %s" % (spec, e))
    return " ".join(fields)


# --------------------------------------------------------------------------- time zones / DST

def load_zone(name):
    """zoneinfo.ZoneInfo(name), or None when Python < 3.9 / tzdata missing."""
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        return None
    try:
        return ZoneInfo(name)
    except Exception:
        return None


def dst_issues(fields, zone, start=None, days=400):
    """Scheduled local times that fall into a DST gap (don't exist) or overlap (happen twice)
    in `zone` within `days` days. Returns a list of (kind, naive datetime)."""
    exp = {n: expand_field_with_step(raw, n, lo, hi, []) for (n, lo, hi), raw in zip(FIELD_SPECS, fields)}
    utc = datetime.timezone.utc
    day = (start or datetime.datetime.now()).date()
    issues = []

    def offset(dt, fold):
        return dt.replace(tzinfo=zone, fold=fold).utcoffset()

    prev = offset(datetime.datetime(day.year, day.month, day.day, 12), 0)
    for _ in range(days):
        day += datetime.timedelta(days=1)
        noon = offset(datetime.datetime(day.year, day.month, day.day, 12), 0)
        if noon != prev or offset(datetime.datetime(day.year, day.month, day.day, 0), 0) != noon:
            # a transition happened on this day (or the previous night): check the scheduled minutes
            # (dom/dow/month matching is the same as next_n_runs)
            sched = next_n_runs(fields, 1440, start=datetime.datetime(day.year, day.month, day.day) -
                                datetime.timedelta(minutes=1))
            for t in sched:
                if t.date() != day:
                    break
                aware0, aware1 = t.replace(tzinfo=zone, fold=0), t.replace(tzinfo=zone, fold=1)
                back = aware0.astimezone(utc).astimezone(zone).replace(tzinfo=None)
                if back != t:
                    issues.append(("gap", t))
                elif aware0.utcoffset() != aware1.utcoffset():
                    issues.append(("overlap", t))
        prev = noon
    return issues


ERRANT_CLI_INFO = {  # read by ci/gen_tools_table.py and ci/conformance.py (docs/CLI-STANDARD.md)
    "network": False,
    "unreachable_exit": None,
    "fail_on_aliases": {},
    "legacy_flags": [],
    "no_fail_on": "the result is not a severity: any error exits 1, warnings alone exit 0",
}

EXAMPLES = """\
Examples:
  $ cron-sanity-checker '*/5 * * * *'
  $ cron-sanity-checker --file /etc/crontab --tz Europe/Berlin
  $ cron-sanity-checker --oncalendar 'Mon..Fri *-*-* 02:30' --show-next 3
  $ cron-sanity-checker --json '0 3 * * 1' > result.json

Failing:
  This tool has no --fail-on: every error finding exits 1, warnings alone exit
  0. Use --json and read "warnings" to fail on those.

Exit codes:
  0  no errors (warnings are possible)
  1  at least one error (or no job lines at all)
  2  usage or input error (bad arguments, a file that cannot be read)
  3  unexpected error
"""


def build_parser():
    ap = ErrantParser(
        prog="cron-sanity-checker",
        description="Check cron schedule expressions for common mistakes.",
        epilog=EXAMPLES)
    ap.add_argument("--version", action="version", version="%(prog)s " + __version__)
    tgt = ap.add_argument_group("Target")
    tgt.add_argument("expression", nargs="?",
                     help="a single cron expression, quoted, e.g. '*/5 * * * *' (the command part is optional: "
                          "'noop' is appended if you pass only 5 fields)")
    tgt.add_argument("--file", metavar="FILE",
                     help="check a crontab-style file (one job per line; CRON_TZ=/TZ= lines set the time zone "
                          "for the lines after them)")
    tgt.add_argument("--oncalendar", metavar="SPEC",
                     help="check a systemd timer OnCalendar= expression instead (e.g. 'Mon..Fri *-*-* 02:30')")
    tgt.add_argument("--tz", metavar="ZONE",
                     help="IANA time zone the schedule runs in (e.g. America/New_York): enables DST gap and "
                          "overlap warnings (default: CRON_TZ/TZ lines in --file, else $TZ)")
    tgt.add_argument("--from", dest="start", metavar="'YYYY-MM-DD HH:MM'",
                     help="compute --show-next run times (and DST checks) from this local time instead of now")
    out = ap.add_argument_group("Output")
    out.add_argument("--show-next", type=int, metavar="N", default=0,
                     help="show the next N run times of each valid job (searches up to 30 years ahead)")
    out.add_argument("--json", action="store_true", help="print one JSON document instead of text")
    out.add_argument("-q", "--quiet", action="store_true",
                     help="print nothing on stdout; the exit code (and errors on stderr) are the result")
    return ap


# BEGIN errant_cli
# Shared command-line block of the Errant Solutions free tools (stdlib only; tested on Python 3.7 to 3.14).
# Source of truth: errant-solutions-web/ci/errant_cli.py. It is vendored between the BEGIN/END markers
# into every single-file tool by ci/sync-errant-cli.py: do not edit the copy in a tool, edit the source
# and run the sync. Standard: errant-solutions-web/docs/CLI-STANDARD.md.
import argparse as _ec_argparse
import difflib as _ec_difflib
import os as _ec_os
import re as _ec_re
import shutil as _ec_shutil
import sys as _ec_sys
import textwrap as _ec_textwrap

ERRANT_CLI_VERSION = 1
ERRANT_HELP_COLUMNS = 80
ERRANT_FAIL_ON = ("high", "medium", "low", "never")


def errant_error(prog, what, todo):
    """The one error style: `<command>: error: <what> (<what to do>)` on stderr. Returns the line."""
    line = "%s: error: %s (%s)" % (prog, what, todo)
    print(line, file=_ec_sys.stderr)
    return line


def errant_selftest():
    """Call first thing in main(): ERRANT_SELFTEST_CRASH=1 forces an unexpected error, so exit code 3 is testable."""
    if _ec_os.environ.get("ERRANT_SELFTEST_CRASH"):
        raise RuntimeError("forced by ERRANT_SELFTEST_CRASH")


def errant_unexpected(prog, exc):
    """The one line for an unexpected error (no traceback); returns the exit code 3."""
    errant_error(prog, "unexpected %s: %s" % (type(exc).__name__, exc),
                 "this is a bug in %s, please report it at https://errant.solutions/contact.html" % prog)
    return 3


def errant_legacy_exit(code, reason):
    """One stderr line for an exit code kept for existing scripts, e.g. `exit 2 (legacy: unreachable target)`."""
    print("exit %d (legacy: %s)" % (code, reason), file=_ec_sys.stderr)


def errant_positive_seconds(text):
    try:
        value = float(text)
    except ValueError:
        value = 0.0
    if not value > 0 or value != value or value == float("inf"):
        raise _ec_argparse.ArgumentTypeError("must be a number of seconds above 0, e.g. 10")
    return value


def errant_add_timeout(parser, default=10.0, what="each network request"):
    """`--timeout SECONDS` for every tool that talks to the network."""
    return parser.add_argument("--timeout", type=errant_positive_seconds, default=default, metavar="SECONDS",
                               help="give up on %s after SECONDS (default %g)" % (what, default))


def errant_add_fail_on(parser, default, aliases=None, what="a finding", extra=""):
    """The one `--fail-on` flag: high|medium|low|never. `aliases` maps a legacy value onto one of them
    (accepted, documented in --help, same exit code as before). Read it with errant_fail_on(args.fail_on, aliases)."""
    aliases = dict(aliases or {})
    note = ""
    if aliases:
        note = " Also accepted: %s." % ", ".join("%s (= %s)" % (k, v) for k, v in sorted(aliases.items()))
    return parser.add_argument(
        "--fail-on", choices=list(ERRANT_FAIL_ON) + sorted(aliases), default=default,
        metavar="{%s}" % ",".join(ERRANT_FAIL_ON),
        help="exit 1 when %s is at or above this severity; never = always exit 0 for findings "
             "(default %s).%s%s" % (what, default, note, (" " + extra) if extra else ""))


def errant_fail_on(value, aliases=None):
    """Map an accepted alias onto high|medium|low|never."""
    return (aliases or {}).get(value, value)


def errant_severity_reaches(severity, fail_on):
    """True when `severity` (high|medium|low, any case) is at or above the canonical `fail_on` threshold."""
    if fail_on == "never":
        return False
    order = {"low": 1, "medium": 2, "high": 3}
    return order.get(str(severity).lower(), 0) >= order[fail_on]


class ErrantFormatter(_ec_argparse.RawDescriptionHelpFormatter):
    """Help at most 80 columns wide, whatever the terminal says; description and epilog are wrapped per
    paragraph (a paragraph with an indented line, such as `Examples:` or `Exit codes:` blocks, is kept as written); a long {a,b,c} choice list is
    shown as the option's name in the usage and spelled out in its help text."""

    def __init__(self, prog, indent_increment=2, max_help_position=24, width=None):
        if width is None:
            width = min(_ec_shutil.get_terminal_size().columns, ERRANT_HELP_COLUMNS) - 2
        super().__init__(prog, indent_increment, max_help_position, width)

    def _fill_text(self, text, width, indent):
        out = []
        for para in _ec_re.split(r"\n\s*\n", text.strip("\n")):
            lines = para.split("\n")
            if lines[0][:1] in (" ", "\t", "$") or any(ln[:1] in (" ", "\t") for ln in lines[1:]):
                out.append("\n".join(indent + ln if ln.strip() else ln for ln in lines))
            else:
                out.append(_ec_textwrap.fill(" ".join(p.strip() for p in lines), max(width, 20), initial_indent=indent,
                                             subsequent_indent=indent, break_long_words=False, break_on_hyphens=False))
        return "\n\n".join(out)

    @staticmethod
    def _long_choices(action):
        return (action.metavar is None and action.choices is not None
                and len(",".join(str(c) for c in action.choices)) > 24)

    def _metavar_formatter(self, action, default_metavar):
        if self._long_choices(action):
            name = action.dest.upper() if action.option_strings else action.dest
            return lambda tuple_size: (name,) * tuple_size
        return super()._metavar_formatter(action, default_metavar)

    def _get_help_string(self, action):
        text = action.help or ""
        if self._long_choices(action):
            text += " (one of: %s)" % ", ".join(str(c) for c in action.choices)
        return text


class ErrantParser(_ec_argparse.ArgumentParser):
    """argparse with the Errant standard behaviour: no abbreviations, did-you-mean for flags and choices,
    help on stderr and exit 2 when nothing (or a required argument) is given, errors in the one style
    `<command>: error: <what> (<what to do>)`, exit code 2 for every usage error."""

    def __init__(self, *args, **kwargs):
        # no allow_abbrev=False: before Python 3.8 it also refuses `-n5` and `-vq`; _ec_check_flags rejects abbreviations itself
        kwargs.setdefault("formatter_class", ErrantFormatter)
        self._ec_help_on_empty = kwargs.pop("help_on_empty", True)
        super().__init__(*args, **kwargs)

    # -- helpers -------------------------------------------------------------------------------------------
    def _ec_flags(self):
        return sorted(f for a in self._actions if a.help != _ec_argparse.SUPPRESS for f in a.option_strings if f.startswith("--"))

    def _ec_known(self):
        return {f for a in self._actions for f in a.option_strings}

    def _ec_hint(self):
        return "run `%s --help`" % self.prog

    def fail(self, what, todo=None):
        """Usage error from tool code: `<command>: error: <what> (<todo>)`, exit 2."""
        errant_error(self.prog, what, todo or self._ec_hint())
        _ec_sys.exit(2)

    def _ec_check_flags(self, args):
        """Unknown flags are reported first (before a missing required argument hides them)."""
        known = self._ec_known()
        for tok in args:
            if tok == "--":
                return
            if not tok.startswith("-") or tok == "-" or _ec_re.match(r"^-\d", tok):
                continue
            name = tok.split("=", 1)[0] if tok.startswith("--") else tok[:2]
            if name in known:
                continue
            near = [f for f in self._ec_flags() if name.startswith("--") and f.startswith(name)][:3]  # an abbreviation
            near = near or _ec_difflib.get_close_matches(name, self._ec_flags(), n=2, cutoff=0.6)
            todo = ("did you mean %s? run `%s --help` for all options" % (" or ".join(near), self.prog)
                    if near else self._ec_hint() + " for the options")
            self.fail("unknown option %s" % name, todo)

    # -- argparse hooks ------------------------------------------------------------------------------------
    def parse_known_args(self, args=None, namespace=None):
        argv = list(_ec_sys.argv[1:] if args is None else args)
        if not argv and self._ec_help_on_empty and self.prefix_chars:
            self.print_help(_ec_sys.stderr)
            _ec_sys.exit(2)
        self._ec_check_flags(argv)
        return super().parse_known_args(argv, namespace)

    def error(self, message):
        m = _ec_re.match(r"the following arguments are required: (.*)$", message)
        if m:
            self.print_help(_ec_sys.stderr)
            print(file=_ec_sys.stderr)
            self.fail("missing required argument: %s" % m.group(1), "see the usage above")
        m = _ec_re.match(r"unrecognized arguments: (.*)$", message)
        if m:
            self.fail("unexpected argument %s" % m.group(1).split()[0], self._ec_hint())
        m = _ec_re.match(r"argument (.+?): invalid choice: '?(.*?)'? \(choose from (.*)\)$", message)
        if m:
            names, bad, shown = m.groups()
            choices = [c.strip().strip("'") for c in shown.split(", ")]
            near = _ec_difflib.get_close_matches(bad, choices, n=2, cutoff=0.5)
            near = near or [c for c in choices if c.lower() == bad.lower()]
            lead = "did you mean %s? " % " or ".join("'%s'" % n for n in near) if near else ""
            self.fail("invalid value '%s' for %s" % (bad, names.split("/")[0]),
                      "%schoose from %s" % (lead, ", ".join(choices)))
        m = _ec_re.match(r"argument (.+?): expected (one argument|at least one argument|\d+ arguments?)$", message)
        if m:
            self.fail("%s needs a value" % m.group(1).split("/")[0], "for example `%s %s VALUE`; %s"
                      % (self.prog, m.group(1).split("/")[0], self._ec_hint()))
        m = _ec_re.match(r"argument (.+?): invalid (int|float|\w+) value: '?(.*?)'?$", message)
        if m:
            kind = {"int": "a whole number", "float": "a number"}.get(m.group(2), "a " + m.group(2))
            self.fail("invalid value '%s' for %s" % (m.group(3), m.group(1).split("/")[0]), "expected " + kind)
        m = _ec_re.match(r"argument (.+?): (.*)$", message)
        if m:
            self.fail("%s: %s" % (m.group(1).split("/")[0], m.group(2)), self._ec_hint())
        self.fail(message, self._ec_hint())
# END errant_cli


def main(argv=None):
    """Entry point. Any unexpected exception is a runtime error (exit 3), never a bare traceback exit 1."""
    try:
        errant_selftest()
        return _main(argv)
    except Exception as exc:  # SystemExit (argparse usage errors, exit 2) is not an Exception
        return errant_unexpected("cron-sanity-checker", exc)


def _main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    start = None
    if args.start:
        try:
            start = datetime.datetime.strptime(args.start.strip(), "%Y-%m-%d %H:%M")
        except ValueError:
            ap.fail(f"--from '{args.start}' is not a date and time", "write it like '2026-01-31 23:59'")
    if args.show_next < 0:
        ap.fail("--show-next must be 0 or more", "use --show-next 3 for the next three runs")

    default_tz = args.tz or os.environ.get("TZ") or None
    if default_tz and default_tz.startswith(":"):
        default_tz = default_tz[1:]
    if args.tz and load_zone(args.tz) is None:
        ap.fail(f"unknown time zone '{args.tz}'", "use an IANA name such as Europe/Berlin; this Python needs 3.9+ with tzdata for time zones")

    lines = []
    source = None
    if sum(bool(x) for x in (args.file, args.expression, args.oncalendar)) > 1:
        ap.fail("an expression, --file and --oncalendar cannot be combined", "give exactly one of them")
    if args.file:
        try:
            with open(args.file) as f:
                lines = f.readlines()
        except (OSError, UnicodeDecodeError) as e:
            ap.fail(f"cannot read --file {args.file}: {e}", "check the path and its permissions")
    elif args.oncalendar:
        try:
            lines = [oncalendar_to_cron(args.oncalendar) + " noop"]
        except CronFieldError as e:
            return _emit(args, [], {"errors": [f"OnCalendar: {e}"], "warnings": []}, code=1)
        source = "OnCalendar=" + args.oncalendar
    elif args.expression:
        parts = args.expression.split()
        if len(parts) == 1 and parts[0].startswith("@"):
            parts.append("noop")
        elif len(parts) == 5:
            parts.append("noop")
        elif len(parts) < 5 and not (parts and parts[0].startswith("@")):
            return _emit(args, [], {"errors": [f"need at least 5 cron fields, got {len(parts)}"], "warnings": []},
                         code=1)
        lines = [" ".join(parts)]
    else:
        ap.print_help(sys.stderr)
        return 2

    results = {"errors": [], "warnings": []}
    jobs = []
    tz = default_tz
    for i, line in enumerate(lines, start=1):
        m = re.match(r"\s*(CRON_TZ|TZ)\s*=\s*['\"]?([^'\"\s]+)", line)
        if m:
            tz = m.group(2)
            if load_zone(tz) is None:
                results["warnings"].append(f"line {i}: {m.group(1)}={tz} is not a time zone this Python knows "
                                           f"(DST checks skipped; needs Python 3.9+ with tzdata)")
            continue
        job = analyze_line(line, i, results)
        if job:
            job["tz"] = tz
            jobs.append(job)

    compute_overlaps(jobs, results)

    for job in jobs:
        job["description"] = describe(job["fields"])
        if job["has_errors"]:
            continue
        zone = load_zone(job["tz"]) if job["tz"] else None
        if zone is not None:
            seen = set()
            for kind, t in dst_issues(job["fields"], zone, start):
                key = (kind, t.strftime("%H:%M"))
                if key in seen:
                    continue
                seen.add(key)
                if kind == "gap":
                    results["warnings"].append(
                        f"line {job['line_no']}: {t:%H:%M} does not exist on {t:%Y-%m-%d} in {job['tz']} "
                        f"(clocks jump forward for DST) -- depending on the cron daemon the run is skipped "
                        f"or moved; schedule outside the transition hour to be safe")
                else:
                    results["warnings"].append(
                        f"line {job['line_no']}: {t:%H:%M} happens twice on {t:%Y-%m-%d} in {job['tz']} "
                        f"(clocks go back for DST) -- some cron daemons run the job twice")
        if args.show_next:
            job["next"] = [r.isoformat(sep=" ") for r in next_n_runs(job["fields"], args.show_next, start=start)]

    code = 1 if (results["errors"] or not jobs) else 0
    return _emit(args, jobs, results, code, source)


def _emit(args, jobs, results, code, source=None):
    if args.quiet:
        return code
    if args.json:
        print(json.dumps({
            "schema_version": 1, "tool": "cron-sanity-checker",
            "version": __version__, "exit_code": code, "source": source,
            "jobs": [{"line": j["line_no"], "schedule": " ".join(j["fields"]), "command": j["command"],
                      "description": j.get("description"), "time_zone": j.get("tz"), "ok": not j["has_errors"],
                      "next": j.get("next")} for j in jobs],
            "errors": results["errors"], "warnings": results["warnings"]}, indent=2))
        return code

    if not jobs:
        print("No valid cron job lines found to analyze.")
        for e in results["errors"]:
            print(f"  ✗ {e}")
        return code
    if source:
        print(f"{source}  =  cron '{' '.join(jobs[0]['fields'])}'")
    for job in jobs:
        status = "ERROR" if job["has_errors"] else "ok"
        tz = f"  [{job['tz']}]" if job.get("tz") else ""
        print(f"[{status}] line {job['line_no']}: {' '.join(job['fields'])}  ->  {job['command']}{tz}")
        if job.get("description"):
            print(f"    {job['description']}")
        if "next" in job:
            for r in job["next"]:
                print(f"    next: {r}")
            if len(job["next"]) < args.show_next:
                print(f"    (only {len(job['next'])} run(s) in the next {HORIZON_YEARS} years)")

    if results["errors"]:
        print("\nERRORS:")
        for e in results["errors"]:
            print(f"  ✗ {e}")
    if results["warnings"]:
        print("\nWARNINGS:")
        for w in results["warnings"]:
            print(f"  ! {w}")
    if not results["errors"] and not results["warnings"]:
        print("\nNo issues found.")
    return code


if __name__ == "__main__":
    sys.exit(main())
