"""Email reports: staff request a report on /dashboard/email-reports/, the cron job
(mooring.cron.EmailReportsCronJob) builds it and emails it to the requester.

Plan: .github/plans/INC-231773-email-reports.md (local-only plans repo).
"""
import csv
import io
import logging
from datetime import date, datetime, time, timedelta

import decouple
import xlsxwriter
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.template.loader import get_template
from django.utils import timezone
from ledger_api_client.ledger_models import EmailUserRO

from mooring import models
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

    def __init__(self, name, header, rows, truncated, filter_lines):
        self.name = name
        self.header = header
        self.rows = rows
        self.truncated = truncated
        self.filter_lines = filter_lines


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

    location_name = 'All'
    if filters.get('location'):
        qs = qs.filter(campground__park_id=filters['location'])
        location_name = dict(location_choices(groups)).get(filters['location'], 'Not in your mooring groups')

    reason_name = 'All'
    if filters.get('reason'):
        qs = qs.filter(closure_reason_id=filters['reason'])
        reason = models.ClosureReason.objects.filter(id=filters['reason']).first()
        reason_name = reason.text if reason else 'Unknown'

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

    filter_lines = [
        'Location: {}'.format(location_name),
        'Reason: {}'.format(reason_name),
        'Closure From: {}'.format(format_date(date_from) or 'not set'),
        'Closure To: {}'.format(format_date(date_to) or 'not set'),
    ]
    return Report('Closure', header, rows, truncated, filter_lines)


REPORT_BUILDERS = {
    'closure': build_closure_report,
}


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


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
                worksheet.write_number(row_index, col, value)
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


def process_request(report_request):
    Request = models.EmailReportRequest
    try:
        user = EmailUserRO.objects.filter(id=report_request.requested_by_id).first()
        if user is None or not user.is_staff:
            raise ReportError('Requester is not staff')
        builder = REPORT_BUILDERS.get(report_request.report_type)
        if builder is None:
            raise ReportError('Unknown report type')

        report = builder(report_request.filters or {}, user_mooring_groups(user), report_request.max_rows)
        filename, content, mime = build_file(report, report_request.file_format)

        context = {
            'report_name': report.name,
            'filter_lines': report.filter_lines,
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
