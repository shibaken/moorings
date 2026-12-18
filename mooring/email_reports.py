"""Email reports: staff request a report on /dashboard/email-reports/, the cron job
(mooring.cron.EmailReportsCronJob) builds it and emails it to the requester.

Plan: .github/plans/INC-231773-email-reports.md (local-only plans repo).
"""
import csv
import io
import logging
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import decouple
import xlsxwriter
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count, Q
from django.template.loader import get_template
from django.utils import timezone
from ledger_api_client.ledger_models import EmailUserRO

from mooring import models
from mooring import utils
from mooring.emails import TemplateEmailBase

logger = logging.getLogger(__name__)

RENTAL_MOORING = 1  # MooringArea.MOORING_SPECIFICATION: 1 Rental Mooring
TIMEOUT_MINUTES = 60
EXCEL_TEXT_MAX = 32767  # longest text xlsxwriter writes into one cell
CUT_MARK = '... (cut)'
FORMULA_START = ('=', '+', '-', '@', '\t', '\r')


class ReportError(Exception):
    """An expected problem; its message is stored on the request."""


class Report(object):
    """Rows of one report, ready to be written to a file."""

    def __init__(self, name, header, rows, truncated, sentence):
        self.name = name
        self.header = header
        self.rows = rows
        self.truncated = truncated
        # What this report contains, with the chosen filter values (see describe())
        self.sentence = sentence


# ---------------------------------------------------------------------------
# Helpers shared by the reports
# ---------------------------------------------------------------------------

def user_mooring_groups(user):
    """Mooring groups the staff member belongs to (staff lists use the same rule)."""
    return list(models.MooringAreaGroup.objects.filter(members__in=[user]))


def rental_moorings(groups):
    """Rental moorings in the given mooring groups."""
    return models.MooringArea.objects.filter(
        mooring_specification=RENTAL_MOORING,
        mooringareagroup__in=groups,
    ).distinct()


def location_choices(groups):
    """(id, name) of locations (MarinePark) that have a rental mooring in the groups."""
    parks = models.MarinePark.objects.filter(marineparks__in=rental_moorings(groups)).distinct().order_by('name')
    return [(p.id, p.name) for p in parks]


def parse_date(value):
    return date.fromisoformat(value) if value else None


def day_start(d):
    """Local midnight at the start of a date, as an aware datetime."""
    return timezone.make_aware(datetime.combine(d, time.min))


def format_datetime(value):
    return timezone.localtime(value).strftime('%Y-%m-%d %H:%M') if value else ''


def format_date(value):
    return value.isoformat() if value else ''


def limit_rows(rows, max_rows):
    """Return (first max_rows rows, True if more rows existed)."""
    rows = list(rows[:max_rows + 1])
    return rows[:max_rows], len(rows) > max_rows


def location_phrase(filters, groups):
    if not filters.get('location'):
        return 'all locations of your mooring groups'
    return dict(location_choices(groups)).get(filters['location'], 'a location outside your mooring groups')


def period_phrase(filters):
    """The chosen From / To dates in words."""
    date_from = format_date(parse_date(filters.get('date_from')))
    date_to = format_date(parse_date(filters.get('date_to')))
    if date_from and date_to:
        return 'overlapping {} to {}'.format(date_from, date_to)
    if date_from:
        return 'on or after {}'.format(date_from)
    if date_to:
        return 'on or before {}'.format(date_to)
    return 'at any time'


# ---------------------------------------------------------------------------
# Closure Report
# ---------------------------------------------------------------------------

CLOSED = 1  # BookingRange.BOOKING_RANGE_CHOICES: 1 Closed


def closure_reason_choices(groups):
    """(id, text) of closure reasons used by closures of rental moorings in the groups."""
    reasons = models.ClosureReason.objects.filter(
        mooringareabookingrange__campground__in=rental_moorings(groups),
        mooringareabookingrange__status=CLOSED,
    ).distinct().order_by('text')
    return [(r.id, r.text) for r in reasons]


def build_closure_report(filters, groups, max_rows):
    qs = models.MooringAreaBookingRange.objects.filter(
        status=CLOSED,
        campground__in=rental_moorings(groups),
    ).select_related('campground__park', 'closure_reason')

    if filters.get('location'):
        qs = qs.filter(campground__park_id=filters['location'])
    if filters.get('reason'):
        qs = qs.filter(closure_reason_id=filters['reason'])

    # Closures whose period overlaps the selected dates. A closure without an
    # end counts as its start moment only (same as the customer availability).
    date_from = parse_date(filters.get('date_from'))
    date_to = parse_date(filters.get('date_to'))
    if date_from:
        start = day_start(date_from)
        qs = qs.filter(Q(range_end__isnull=False, range_end__gt=start) | Q(range_end__isnull=True, range_start__gte=start))
    if date_to:
        end = day_start(date_to + timedelta(days=1))
        qs = qs.filter(range_start__lt=end)

    qs = qs.order_by('campground__name', 'range_start', 'id')
    closures, truncated = limit_rows(qs, max_rows)

    header = ['Mooring', 'Location', 'Closure Start', 'Closure End', 'Reason', 'Details', 'Created', 'Last Updated']
    rows = []
    for c in closures:
        rows.append([
            c.campground.name or '',
            c.campground.park.name,
            format_datetime(c.range_start),
            format_datetime(c.range_end),
            c.closure_reason.text if c.closure_reason else '',
            c.details or '',
            format_datetime(c.created),
            format_datetime(c.updated_on),
        ])

    return Report('Closure', header, rows, truncated, describe_closure(filters, groups))


def describe_closure(filters, groups):
    reason = 'any reason'
    if filters.get('reason'):
        r = models.ClosureReason.objects.filter(id=filters['reason']).first()
        reason = 'reason "{}"'.format(r.text) if r else 'an unknown reason'
    return 'Closures of rental moorings in {}, {}, {}.'.format(location_phrase(filters, groups), reason, period_phrase(filters))


# ---------------------------------------------------------------------------
# Booking Report
# ---------------------------------------------------------------------------

# A booking row (MooringsiteBooking) keeps its own booking_type after payment;
# only the parent Booking changes. So the parent Booking decides the status.
BOOKING_STATUS_FILTERS = {
    # Booking.BOOKING_TYPE_CHOICES: 0 Reception, 1 Internet, 2 Black booking
    'confirmed': Q(booking__booking_type__in=[0, 1, 2], booking__is_canceled=False),
    'temporary': Q(booking__booking_type=3),
    'cancelled': Q(booking__booking_type=4),
    'all': Q(),
}
BOOKING_STATUS_PHRASES = {
    'confirmed': 'Confirmed bookings',
    'temporary': 'Temporary reservations',
    'cancelled': 'Cancelled bookings',
    'all': 'All bookings',
}
TEMPORARY_RESERVATION = 3


def row_period(row):
    """(start, end, no_time) of a booking row. Rows made by the older booking
    code have only a date: they count as that whole local day."""
    if row.from_dt and row.to_dt:
        return row.from_dt, row.to_dt, False
    return day_start(row.date), day_start(row.date + timedelta(days=1)), True


def rows_in_window(qs, start, end):
    """Booking rows whose period overlaps [start, end); start or end may be None."""
    timed = Q(from_dt__isnull=False, to_dt__isnull=False)
    date_only = Q(from_dt__isnull=True) | Q(to_dt__isnull=True)
    if start:
        timed &= Q(to_dt__gt=start)
        date_only &= Q(date__gte=timezone.localtime(start).date())
    if end:
        timed &= Q(from_dt__lt=end)
        date_only &= Q(date__lt=timezone.localtime(end).date())
    return qs.filter(timed | date_only)


def overlapping_references(rows):
    """For each row id: references of Confirmed rows of OTHER bookings on the
    same mooring site whose period overlaps it. All Confirmed rows are
    searched, not only the rows in the report."""
    if not rows:
        return {}
    periods = {r.id: row_period(r) for r in rows}
    window_start = min(p[0] for p in periods.values())
    window_end = max(p[1] for p in periods.values())
    candidates = rows_in_window(
        models.MooringsiteBooking.objects.filter(
            BOOKING_STATUS_FILTERS['confirmed'],
            campsite_id__in={r.campsite_id for r in rows},
        ),
        window_start, window_end,
    ).select_related('booking')

    by_site = {}
    for c in candidates:
        by_site.setdefault(c.campsite_id, []).append((row_period(c), c.booking_id, c.booking.confirmation_number))

    result = {}
    for r in rows:
        start, end, _ = periods[r.id]
        refs = []
        for (c_start, c_end, _), booking_id, reference in by_site.get(r.campsite_id, []):
            # Strict overlap: periods that only touch are not a double booking
            if booking_id != r.booking_id and c_start < end and start < c_end and reference not in refs:
                refs.append(reference)
        result[r.id] = refs
    return result


def build_booking_report(filters, groups, max_rows):
    qs = models.MooringsiteBooking.objects.filter(
        booking__isnull=False,
        campsite__mooringarea__in=rental_moorings(groups),
    ).select_related('campsite__mooringarea__park', 'booking')

    if filters.get('location'):
        qs = qs.filter(campsite__mooringarea__park_id=filters['location'])

    overlapping_only, status = booking_status(filters)
    qs = qs.filter(BOOKING_STATUS_FILTERS[status])

    date_from = parse_date(filters.get('date_from'))
    date_to = parse_date(filters.get('date_to'))
    qs = rows_in_window(
        qs,
        day_start(date_from) if date_from else None,
        day_start(date_to + timedelta(days=1)) if date_to else None,
    )
    qs = qs.order_by('campsite__mooringarea__park__name', 'campsite__mooringarea__name', 'from_dt', 'date', 'id')

    if overlapping_only:
        # Every row has to be checked before the limit is applied
        all_rows = list(qs)
        overlaps = overlapping_references(all_rows)
        matching = [r for r in all_rows if overlaps[r.id]]
        booking_rows, truncated = matching[:max_rows], len(matching) > max_rows
    else:
        booking_rows, truncated = limit_rows(qs, max_rows)
        overlaps = {}

    # Vessel regos only for the bookings in the file (one query)
    regos = {}
    for v in models.BookingVehicleRego.objects.filter(booking_id__in={r.booking_id for r in booking_rows}).order_by('id'):
        regos.setdefault(v.booking_id, []).append(v.rego)

    header = ['Mooring', 'Location', 'Booking Start', 'Booking End', 'Booking Reference', 'Booking Status',
              'Customer Name', 'Phone', 'Vessel Rego', 'Date Booked', 'Reservation Expiry', 'Overlaps With', 'Note']
    rows = []
    for r in booking_rows:
        booking = r.booking
        details = booking.details if isinstance(booking.details, dict) else {}
        start, end, no_time = row_period(r)
        name = '{} {}'.format(details.get('first_name') or '', details.get('last_name') or '').strip()
        rows.append([
            r.campsite.mooringarea.name or '',
            r.campsite.mooringarea.park.name,
            format_datetime(start),
            format_datetime(end),
            booking.confirmation_number,
            booking.get_booking_type_display(),
            name,
            details.get('phone') or '',
            ', '.join(regos.get(booking.id, [])),
            format_datetime(booking.created),
            format_datetime(booking.expiry_time) if booking.booking_type == TEMPORARY_RESERVATION else '',
            ', '.join(overlaps.get(r.id, [])),
            'No time (whole day)' if no_time else '',
        ])

    return Report('Booking', header, rows, truncated, describe_booking(filters, groups))


def booking_status(filters):
    """(overlapping_only, status). Only confirmed bookings can be a double booking."""
    overlapping_only = bool(filters.get('overlapping_only'))
    status = 'confirmed' if overlapping_only else (filters.get('status') or 'confirmed')
    return overlapping_only, status


def describe_booking(filters, groups):
    overlapping_only, status = booking_status(filters)
    sentence = '{} on rental moorings in {}, with a booked period {}'.format(
        BOOKING_STATUS_PHRASES[status], location_phrase(filters, groups), period_phrase(filters))
    if overlapping_only:
        sentence += ', only those that overlap another booking on the same mooring site'
    return sentence + '.'


# ---------------------------------------------------------------------------
# Admissions Report
# ---------------------------------------------------------------------------

# AdmissionsBooking.BOOKING_TYPE_CHOICES: 0 Reception, 1 Internet, 2 Black booking,
# 3 In-complete booking, 4 Cancelled booking
ADMISSIONS_STATUS_TYPES = {
    'confirmed': [0, 1, 2],
    'incomplete': [3],
    'cancelled': [4],
    'all': None,
}
ADMISSIONS_STATUS_PHRASES = {
    'confirmed': 'Confirmed daily admissions',
    'incomplete': 'Incomplete daily admissions',
    'cancelled': 'Cancelled daily admissions',
    'all': 'All daily admissions',
}


def admissions_location_choices(groups):
    """(id, text) of admission locations of the mooring groups."""
    locations = models.AdmissionsLocation.objects.filter(mooring_group__in=groups).order_by('text')
    return [(l.id, l.text) for l in locations]


def build_admissions_report(filters, groups, max_rows):
    # The location is on each AdmissionsLine. Admissions bought together with a
    # mooring booking have no AdmissionsBooking.location, so both are checked.
    allowed = [lid for lid, _ in admissions_location_choices(groups)]
    qs = models.AdmissionsBooking.objects.filter(Q(admissionsline__location_id__in=allowed) | Q(location_id__in=allowed))

    if filters.get('location'):
        qs = qs.filter(Q(admissionsline__location_id=filters['location']) | Q(location_id=filters['location']))

    status = filters.get('status') or 'confirmed'
    if ADMISSIONS_STATUS_TYPES[status] is not None:
        qs = qs.filter(booking_type__in=ADMISSIONS_STATUS_TYPES[status])

    # At least one line with an arrival date in the range (both conditions in
    # one filter() call so that they apply to the same line)
    date_from = parse_date(filters.get('date_from'))
    date_to = parse_date(filters.get('date_to'))
    arrival = {}
    if date_from:
        arrival['admissionsline__arrivalDate__gte'] = date_from
    if date_to:
        arrival['admissionsline__arrivalDate__lte'] = date_to
    if arrival:
        qs = qs.filter(**arrival)

    qs = qs.distinct().order_by('-created', '-id').select_related('location').prefetch_related('admissionsline_set__location')
    admissions, truncated = limit_rows(qs, max_rows)

    # Customer names are in Ledger (EmailUserRO, ledger_db): one query for all rows
    customer_ids = {a.customer_id for a in admissions if a.customer_id}
    names = {u.id: '{} {}'.format(u.first_name or '', u.last_name or '').strip()
             for u in EmailUserRO.objects.filter(id__in=customer_ids)}
    # Mooring bookings that include the admission (Booking.admission_payment)
    mooring_bookings = {}
    for admission_id, booking_id in models.Booking.objects.filter(
            admission_payment_id__in=[a.id for a in admissions]).values_list('admission_payment_id', 'id').order_by('id'):
        mooring_bookings.setdefault(admission_id, []).append('PS{}'.format(booking_id))

    header = ['Reference', 'Location', 'Arrival Dates', 'Overnight', 'Adults', 'Concessions', 'Children', 'Infants',
              'Vessel Rego', 'Total Cost', 'Status', 'Customer Name', 'Mobile', 'Created', 'Mooring Booking']
    rows = []
    for a in admissions:
        lines = sorted(a.admissionsline_set.all(), key=lambda l: (l.arrivalDate, l.id))
        locations = []
        for l in lines:
            if l.location and l.location.text not in locations:
                locations.append(l.location.text)
        if not locations and a.location:
            locations.append(a.location.text)
        rows.append([
            a.confirmation_number,
            ', '.join(locations),
            ', '.join(format_date(l.arrivalDate) for l in lines),
            'Yes' if any(l.overnightStay for l in lines) else 'No',
            a.noOfAdults,
            a.noOfConcessions,
            a.noOfChildren,
            a.noOfInfants,
            a.vesselRegNo or '',
            a.totalCost,
            a.get_booking_type_display(),
            names.get(a.customer_id, ''),
            a.mobile or '',
            format_datetime(a.created),
            ', '.join(mooring_bookings.get(a.id, [])),
        ])

    return Report('Admissions', header, rows, truncated, describe_admissions(filters, groups))


def describe_admissions(filters, groups):
    status = filters.get('status') or 'confirmed'
    if filters.get('location'):
        location = dict(admissions_location_choices(groups)).get(filters['location'], 'a location outside your mooring groups')
    else:
        location = 'all admission locations of your mooring groups'
    date_from = format_date(parse_date(filters.get('date_from')))
    date_to = format_date(parse_date(filters.get('date_to')))
    if date_from and date_to:
        dates = 'between {} and {}'.format(date_from, date_to)
    elif date_from:
        dates = 'on or after {}'.format(date_from)
    elif date_to:
        dates = 'on or before {}'.format(date_to)
    else:
        dates = 'at any time'
    return '{} in {}, with an arrival date {}.'.format(ADMISSIONS_STATUS_PHRASES[status], location, dates)


# ---------------------------------------------------------------------------
# Mooring Report
# ---------------------------------------------------------------------------

OPEN = 0  # BookingRange.BOOKING_RANGE_CHOICES: 0 Open
STATUS_TODAY_NAMES = {'all': 'any status today', 'open': 'open today', 'closed': 'closed today'}

# Booking rows that make a mooring not free: the same rows the customer
# availability (utils.get_campsite_availability) treats as taken. The parent
# Booking decides; a temporary reservation (3) or a type 5 booking counts until
# its expiry_time has passed (no expiry_time = still counts). `now` is the
# moment the report is built.
def occupying_booking(now):
    return (
        Q(booking__booking_type__in=[0, 1, 2], booking__is_canceled=False)
        | (Q(booking__booking_type__in=[3, 5]) & (Q(booking__expiry_time__isnull=True) | Q(booking__expiry_time__gte=now)))
    )


def status_today(moorings, now):
    """{mooring id: (is_open, current closure or None)} with the rules of
    MooringArea._is_open and _get_current_closure, read from the database
    directly (those methods keep their result in the cache for 60 seconds).
    Closed if a Closed range covers now (it needs an end date); otherwise
    open if an Open range covers now (no end date allowed); otherwise closed.
    The current closure is the Closed range covering now with the OLDEST
    updated_on, as _get_current_closure orders them."""
    ranges = models.MooringAreaBookingRange.objects.filter(
        campground__in=moorings, range_start__lte=now,
    ).filter(Q(range_end__gte=now) | Q(range_end__isnull=True)).select_related('closure_reason').order_by('updated_on', 'id')
    has_open = set()
    closures = {}
    for r in ranges:
        if r.status == CLOSED and r.range_end is not None:
            closures.setdefault(r.campground_id, r)  # first = oldest updated_on
        elif r.status == OPEN:
            has_open.add(r.campground_id)
    result = {}
    for m in moorings:
        closure = closures.get(m.id)
        result[m.id] = (closure is None and m.id in has_open, closure)
    return result


def occupancy(moorings, start, end, now):
    """{mooring id: [(start, end, kind, text)]} closures ('closed') and booking
    rows ('booked') that overlap [start, end), in start order. A closure
    without an end counts as its start moment only (same as the customer
    availability)."""
    found = {}
    closures = models.MooringAreaBookingRange.objects.filter(status=CLOSED, campground__in=moorings).filter(
        Q(range_end__isnull=False, range_start__lt=end, range_end__gt=start)
        | Q(range_end__isnull=True, range_start__gte=start, range_start__lt=end)
    ).select_related('closure_reason')
    for c in closures:
        reason = c.closure_reason.text if c.closure_reason else 'no reason'
        text = 'Closed ({}) {} to {}'.format(reason, format_datetime(c.range_start), format_datetime(c.range_end) or 'no end')
        found.setdefault(c.campground_id, []).append((c.range_start, c.range_end or c.range_start, 'closed', text))
    rows = rows_in_window(
        models.MooringsiteBooking.objects.filter(occupying_booking(now), booking__isnull=False, campsite__mooringarea__in=moorings),
        start, end,
    ).select_related('booking', 'campsite')
    for r in rows:
        r_start, r_end, _ = row_period(r)
        text = '{} {} to {} ({})'.format(r.booking.confirmation_number, format_datetime(r_start), format_datetime(r_end),
                                        r.booking.get_booking_type_display())
        found.setdefault(r.campsite.mooringarea_id, []).append((r_start, r_end, 'booked', text))
    for items in found.values():
        items.sort(key=lambda item: item[0])
    return found


BOOKABLE_ONLINE_TYPE = 0  # MooringArea.MOORING_TYPE_CHOICES: 0 Bookable Online
BOOKABLE_PER_SITE = 0  # MooringArea.SITE_TYPE_CHOICES: 0 Bookable Per Site


def period_windows(day, periods):
    """(start, end) of each booking period of the day, as the availability code
    builds them: the day plus start_time / finish_time; a finish before the
    start is on the next day (e.g. 10:00 to 09:59)."""
    windows = []
    for period in periods:
        if period.get('start_time') is None or period.get('finish_time') is None:
            continue
        start = timezone.make_aware(datetime.combine(day, period['start_time']))
        end = timezone.make_aware(datetime.combine(day, period['finish_time']))
        if end < start:
            end += timedelta(days=1)
        windows.append((start, end))
    return windows


def overlaps_periods(items, kind, windows):
    """True when an occupancy item of this kind overlaps one of the period
    windows. Touching counts, as in the availability code (it compares with
    >= and <=). A closure without an end is the moment it starts."""
    for start, end, item_kind, _ in items:
        if item_kind != kind:
            continue
        for window_start, window_end in windows:
            if start <= window_end and end >= window_start:
                return True
    return False


def bookable_online(mooring, date_from, date_to, items, today):
    """('Yes' / 'No' / 'Unknown', reason): can a customer book every day
    date_from..date_to on the customer page? Built in the same way as the
    customer API (BaseAvailabilityViewSet2.retrieve): the periods of each day
    come from utils.get_visit_rates, each period starts as 'open', and it
    gets the status from utils.get_campsite_availability when that returned
    a status for the period. The departure date is date_to + 1 day, so the
    days shown are date_from..date_to, as on the customer page."""
    if mooring.mooring_type != BOOKABLE_ONLINE_TYPE:
        # The customer API refuses these moorings ("Mooring doesn't support online bookings")
        return 'No', 'Not bookable online (Mooring Type: {})'.format(mooring.get_mooring_type_display())
    if mooring.site_type != BOOKABLE_PER_SITE:
        # The customer API builds the page by site class for these moorings
        # (api.py, "if ground.site_type in (1, 2)"); that path is not copied here.
        return 'Unknown', 'Customer page groups this mooring by site class (not checked)'
    sites = models.Mooringsite.objects.filter(mooringarea=mooring)
    if not sites.exists():
        return 'No', 'No mooring site'
    departure = date_to + timedelta(days=1)
    try:
        rates = utils.get_visit_rates(sites, date_from, departure)
        availability = utils.get_campsite_availability(sites, date_from, departure, None, None)
    except Exception:
        # The availability code can raise for one mooring; only this row is affected
        logger.exception('Bookable Online check failed for mooring %s', mooring.id)
        return 'Unknown', 'The availability check failed (see the log)'

    day = date_from
    while day <= date_to:
        statuses = []
        periods = []
        for site in sites:
            day_result = availability.get(site.pk, {}).get(day)
            status_map = day_result[1] if day_result else None
            for period in rates[site.pk][day]['booking_period']:
                status = 'open'
                if status_map and period['id'] in status_map:
                    status = status_map[period['id']]
                statuses.append(status)
                periods.append(period)
        if 'open' not in statuses:
            if day < today:
                reason = 'Past date'
            elif not statuses:
                reason = 'No rate'
            elif 'toofar' in statuses:
                reason = 'Too far ahead'
            elif 'maxstay' in statuses:
                reason = 'Over max stay'
            # Which item closes the day's periods (their real times, not the calendar day)
            elif overlaps_periods(items, 'closed', period_windows(day, periods)):
                reason = 'Closed'
            elif overlaps_periods(items, 'booked', period_windows(day, periods)):
                reason = 'Booked'
            else:
                reason = 'Not available'
            return 'No', '{} ({})'.format(reason, format_date(day))
        day += timedelta(days=1)
    return 'Yes', ''


def build_mooring_report(filters, groups, max_rows):
    qs = rental_moorings(groups).select_related('park').annotate(site_count=Count('campsites', distinct=True))
    if filters.get('location'):
        qs = qs.filter(park_id=filters['location'])
    moorings = list(qs.order_by('park__name', 'name', 'id'))

    now = timezone.now()
    statuses = status_today(moorings, now)
    wanted = filters.get('status_today') or 'all'
    if wanted != 'all':
        moorings = [m for m in moorings if statuses[m.id][0] == (wanted == 'open')]

    date_from = parse_date(filters.get('date_from'))
    date_to = parse_date(filters.get('date_to'))
    check_free = bool(date_from and date_to)
    conflicts = occupancy(moorings, day_start(date_from), day_start(date_to + timedelta(days=1)), now) if check_free else {}

    moorings, truncated = moorings[:max_rows], len(moorings) > max_rows

    header = ['Mooring', 'Location', 'Physical Type', 'Class', 'Mooring Type', 'Vessel Size Limit', 'Vessel Draft Limit',
              'Vessel Beam Limit', 'Vessel Weight Limit', 'Status Today', 'Current Closure Reason', 'Current Closure End']
    if check_free:
        header += ['Free', 'Conflicts', 'Bookable Online', 'Bookable Online Reason']
    today = timezone.localdate()
    rows = []
    for m in moorings:
        is_open, closure = statuses[m.id]
        row = [
            m.name or '',
            m.park.name,
            m.get_mooring_physical_type_display(),
            m.get_mooring_class_display(),
            m.get_mooring_type_display(),
            m.vessel_size_limit,
            m.vessel_draft_limit,
            m.vessel_beam_limit,
            m.vessel_weight_limit,
            'Open' if is_open else 'Closed',
            (closure.closure_reason.text if closure.closure_reason else '') if closure else '',
            format_datetime(closure.range_end) if closure else '',
        ]
        if check_free:
            items = conflicts.get(m.id, [])
            if m.site_count == 0:
                row += ['No site', '']
            else:
                row += ['No' if items else 'Yes', '; '.join(item[3] for item in items)]
            row += list(bookable_online(m, date_from, date_to, items, today))
        rows.append(row)

    return Report('Mooring', header, rows, truncated, describe_mooring(filters, groups))


def describe_mooring(filters, groups):
    sentence = 'Rental moorings in {}, {}'.format(
        location_phrase(filters, groups), STATUS_TODAY_NAMES[filters.get('status_today') or 'all'])
    date_from = format_date(parse_date(filters.get('date_from')))
    date_to = format_date(parse_date(filters.get('date_to')))
    if date_from and date_to:
        sentence += ', with Free and Bookable Online checked for {} to {}'.format(date_from, date_to)
    return sentence + '.'


REPORT_BUILDERS = {
    'closure': build_closure_report,
    'booking': build_booking_report,
    'admissions': build_admissions_report,
    'mooring': build_mooring_report,
}

# One sentence that says what the report contains, with the chosen filter
# values. Used in the email and in the message after a request.
REPORT_DESCRIBERS = {
    'closure': describe_closure,
    'booking': describe_booking,
    'admissions': describe_admissions,
    'mooring': describe_mooring,
}


def describe(report_type, filters, groups):
    return REPORT_DESCRIBERS[report_type](filters or {}, groups)

# What each report shows in general. The summary is shown on the page; the
# column meanings are listed in the email. Keep them in line with the builders.
REPORT_DESCRIPTIONS = {
    'closure': {
        'summary': 'One row per closure (closed period) of a rental mooring: when it starts '
                   'and ends, the reason and the staff notes. Open periods are not included.',
        'columns': [
            ('Mooring', 'Name of the rental mooring.'),
            ('Location', 'Marine park of the mooring.'),
            ('Closure Start / Closure End', 'Closed period (Perth time). Closure End is empty when the closure has no end date.'),
            ('Reason', 'Closure reason chosen by staff.'),
            ('Details', 'Notes entered by staff.'),
            ('Created / Last Updated', 'When the closure was added and last changed.'),
        ],
        'not_included': [
            'Moorings outside your mooring groups, and private moorings.',
            'Open periods (only closed periods are listed).',
        ],
    },
    'booking': {
        'summary': 'One row per booked period of a rental mooring: which mooring, from when to when, '
                   'and who booked it. One booking (PS number) has several rows when it covers several '
                   'moorings or periods. Tick "Overlapping bookings only" to list double bookings.',
        'columns': [
            ('Mooring', 'Name of the booked rental mooring.'),
            ('Location', 'Marine park of the mooring.'),
            ('Booking Start / Booking End', 'Booked period (Perth time).'),
            ('Booking Reference', 'PS number of the booking.'),
            ('Booking Status', 'Status of the booking, e.g. Internet booking.'),
            ('Customer Name / Phone', 'As entered in the booking.'),
            ('Vessel Rego', 'Vessel registrations of the booking.'),
            ('Date Booked', 'When the booking was created.'),
            ('Reservation Expiry', 'Only for temporary reservations: when the unpaid checkout expires.'),
            ('Overlaps With', 'Only with "Overlapping bookings only": other bookings on the same mooring site in the same period.'),
            ('Note', '"No time (whole day)": an older booking stored with a date only; it counts as the whole day.'),
        ],
        'not_included': [
            'Moorings outside your mooring groups, and private moorings.',
            'Booking rows without a booking.',
            'Bookings cancelled with "Cancel Booking", because that removes their rows.',
        ],
    },
    'mooring': {
        'summary': 'One row per rental mooring: its type and vessel limits, whether it is open today, and, when '
                   'Free From and Free To are given, whether it is free (no closure and no booking) on those dates '
                   'and whether customers can book it online for those dates.',
        'columns': [
            ('Mooring', 'Name of the rental mooring.'),
            ('Location', 'Marine park of the mooring.'),
            ('Physical Type / Class / Mooring Type', 'Settings of the mooring. Mooring Type "Bookable Online" means customers can book it online.'),
            ('Vessel Size / Draft / Beam / Weight Limit', 'Largest vessel the mooring takes.'),
            ('Status Today', 'Same rule as the staff Moorings list: Open when an open period covers now and no closed period does.'),
            ('Current Closure Reason / End', 'The closed period that covers now (empty when open).'),
            ('Free', 'Only with Free From/To: Yes when no closure and no booking overlaps the dates. Confirmed bookings '
                     'and temporary reservations that have not expired count as bookings.'),
            ('Conflicts', 'Only with Free From/To: the closures and bookings that make the mooring not free (Perth time).'),
            ('Bookable Online', 'Only with Free From/To: Yes when the customer booking page offers at least one booking '
                                'period on every day, worked out in the same way as that page (for the whole dates as one stay).'),
            ('Bookable Online Reason', 'When not bookable: the reason and the first day that fails, e.g. "Booked (2026-12-20)", '
                                       '"Too far ahead", "Over max stay", "No rate", "Past date", "Not bookable online".'),
        ],
        'not_included': [
            'Moorings outside your mooring groups, and private moorings.',
            'Free does not check prices, booking periods, the advance booking limit, the maximum stay or the vessel limits.',
            'Bookable Online does not apply the vessel limits (the customer page shows only moorings that fit the vessel).',
        ],
    },
    'admissions': {
        'summary': 'One row per daily admission (AD number), bought on its own or together with a mooring booking: '
                   'arrival dates, number of people, cost and customer.',
        'columns': [
            ('Reference', 'AD number of the admission.'),
            ('Location', 'Admission location(s) of the arrival dates.'),
            ('Arrival Dates', 'All arrival dates of the admission.'),
            ('Overnight', 'Yes when at least one arrival date includes an overnight stay.'),
            ('Adults / Concessions / Children / Infants', 'Number of people.'),
            ('Vessel Rego', 'Vessel registration entered for the admission.'),
            ('Total Cost', 'Total cost of the admission.'),
            ('Status', 'Status of the admission, e.g. Internet booking.'),
            ('Customer Name', 'Name of the customer account (from Ledger).'),
            ('Mobile', 'Mobile number entered for the admission.'),
            ('Created', 'When the admission was created.'),
            ('Mooring Booking', 'PS number of the mooring booking the admission was bought with; empty when bought on its own.'),
        ],
        'not_included': [
            'Admissions whose locations are outside your mooring groups.',
            'Admissions without any arrival date line and without a location.',
        ],
    },
}


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def is_number(value):
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def build_excel(report):
    output = io.BytesIO()
    # in_memory: no temp files. strings_to_formulas off: text starting with
    # '=' stays text (cells are also written with write_string).
    workbook = xlsxwriter.Workbook(output, {'in_memory': True, 'strings_to_formulas': False})
    worksheet = workbook.add_worksheet('{} Report'.format(report.name))
    bold = workbook.add_format({'bold': True})
    widths = [len(h) for h in report.header]

    for col, title in enumerate(report.header):
        worksheet.write_string(0, col, title, bold)
    for row_index, row in enumerate(report.rows, start=1):
        for col, value in enumerate(row):
            if is_number(value):
                worksheet.write_number(row_index, col, float(value))
                text_length = len(str(value))
            else:
                text = '' if value is None else str(value)
                if len(text) > EXCEL_TEXT_MAX:
                    text = text[:EXCEL_TEXT_MAX - len(CUT_MARK)] + CUT_MARK
                worksheet.write_string(row_index, col, text)
                text_length = len(text)
            widths[col] = max(widths[col], text_length)

    for col, width in enumerate(widths):
        worksheet.set_column(col, col, min(width, 60) + 2)
    worksheet.freeze_panes(1, 0)
    workbook.close()
    return output.getvalue()


def csv_text(value):
    """Text for a CSV cell. A leading ' stops a spreadsheet from running it as a formula."""
    if value is None:
        return ''
    if is_number(value):
        return value
    text = str(value)
    if text.startswith(FORMULA_START):
        text = "'" + text
    return text


def build_csv(report):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(report.header)
    for row in report.rows:
        writer.writerow([csv_text(v) for v in row])
    # BOM so that Excel opens the UTF-8 file with the right characters
    return ('﻿' + output.getvalue()).encode('utf-8')


def build_file(report, file_format):
    stamp = timezone.localtime().strftime('%Y-%m-%d %H%M')
    base_name = 'Mooring Booking - {} Report - {}'.format(report.name, stamp)
    if file_format == 'excel':
        return (base_name + '.xlsx', build_excel(report),
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    if file_format == 'csv':
        return (base_name + '.csv', build_csv(report), 'text/csv')
    raise ReportError('Unknown file format')


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

def send_report_email(to_address, subject, context, attachment):
    """Send the report the same way as emails.sendHtmlEmail with the
    'system-oim' layout, but return the real result of wagov_utils
    TemplateEmailBase.send(): False = EMAIL_DELIVERY is off, None = sending
    failed, otherwise sent. (sendHtmlEmail returns True also when sending failed.)"""
    to = [to_address]
    override_email = decouple.config('OVERRIDE_EMAIL', default=None)
    if override_email is not None:
        to = override_email.split(',')
    context = dict(context)
    context['version'] = settings.VERSION_NO
    context['body'] = get_template('mooring/email/email_report.html').render(context)
    email_obj = TemplateEmailBase(subject=subject, html_template='mooring/email/base_email-oim.html')
    email_obj.txt_template = 'mooring/email/html_only.txt'
    return email_obj.send(to, from_address=settings.DEFAULT_FROM_EMAIL, context=context, attachments=[attachment])


# ---------------------------------------------------------------------------
# Queue processing (called by the cron job)
# ---------------------------------------------------------------------------

def process_pending_requests():
    Request = models.EmailReportRequest
    now = timezone.now()

    # A request still Running after the timeout is given up (no retry, so the
    # same report is not sent twice).
    Request.objects.filter(
        status=Request.STATUS_RUNNING,
        started_at__lt=now - timedelta(minutes=TIMEOUT_MINUTES),
    ).update(status=Request.STATUS_FAILED, error='Timed out', finished_at=now)

    # Take the oldest pending requests. skip_locked: a second run at the same
    # time takes other rows instead of the same ones.
    with transaction.atomic():
        ids = list(
            Request.objects.select_for_update(skip_locked=True)
            .filter(status=Request.STATUS_PENDING)
            .order_by('id')
            .values_list('id', flat=True)[:settings.EMAIL_REPORTS_PER_RUN]
        )
        Request.objects.filter(id__in=ids).update(status=Request.STATUS_RUNNING, started_at=timezone.now())

    for request_id in ids:
        process_request(Request.objects.get(id=request_id))


def build_report(report_type, filters, user, max_rows):
    """Build a report from ONE snapshot of the database: every query of the
    report sees the same moment, and nothing can be written meanwhile
    (REPEATABLE READ READ ONLY). Customer names read from Ledger (ledger_db)
    use another connection and are not part of the snapshot."""
    builder = REPORT_BUILDERS.get(report_type)
    if builder is None:
        raise ReportError('Unknown report type')
    if connection.in_atomic_block:
        # SET TRANSACTION must be the first statement of the transaction
        raise ReportError('A report must not be built inside another transaction')
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        built_at = timezone.now()
        report = builder(filters or {}, user_mooring_groups(user), max_rows)
    report.built_at = built_at
    return report


def process_request(report_request):
    Request = models.EmailReportRequest
    try:
        user = EmailUserRO.objects.filter(id=report_request.requested_by_id).first()
        if user is None or not user.is_staff:
            raise ReportError('Requester is not staff')

        report = build_report(report_request.report_type, report_request.filters, user, report_request.max_rows)
        filename, content, mime = build_file(report, report_request.file_format)

        description = REPORT_DESCRIPTIONS.get(report_request.report_type, {})
        context = {
            'report_name': report.name,
            'sentence': report.sentence,
            'built_at': format_datetime(report.built_at),
            'requested_at': format_datetime(report_request.created),
            'columns': description.get('columns', []),
            'not_included': description.get('not_included', []),
            'row_count': len(report.rows),
            'truncated': report.truncated,
            'max_rows': report_request.max_rows,
        }
        result = send_report_email(
            report_request.requested_email,
            'Mooring Booking - {} Report'.format(report.name),
            context,
            (filename, content, mime),
        )
        if result is None:
            raise ReportError('Email could not be sent (see the email log)')
        report_request.status = Request.STATUS_COMPLETED
        report_request.row_count = len(report.rows)
        report_request.error = 'Email delivery is off' if result is False else ''
    except Exception as e:
        logger.exception('Email report request %s failed', report_request.id)
        report_request.status = Request.STATUS_FAILED
        # Class and message only; no report data
        report_request.error = '{}: {}'.format(type(e).__name__, e)[:1000]
    report_request.finished_at = timezone.now()
    report_request.save()
