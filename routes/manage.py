"""Insert and update reservations using the Phase 2 database schema."""

from datetime import date

from flask import (
    Blueprint,
    redirect,
    render_template,
    request,
    url_for
)
from psycopg2 import errors

from db import get_db

manage_bp = Blueprint("manage", __name__)


# Every status allowed by the reservation CHECK constraint.

STATUSES = (
    "pending",
    "confirmed",
    "cancelled",
    "checked_in",
    "completed"
)

# A brand-new reservation can only start as pending or confirmed.

NEW_STATUSES = (
    "pending",
    "confirmed"
)

# Reservations with these statuses still hold the room.

ACTIVE_STATUSES = (
    "pending",
    "confirmed",
    "checked_in"
)

DATES_ERROR = (
    "The database rejected this reservation: "
    "the check-out date must be after the check-in date "
    "(CHECK constraint chk_reservation_dates)."
)


class ReservationError(Exception):
    """A business-rule violation shown to the user as an error box."""


# ---------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------

def parse_int(value):
    """Return value as an int, or None if it is missing/invalid."""

    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_date(value):
    """Return an ISO date string (YYYY-MM-DD) as a date, or None."""

    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def load_form_options(cursor):
    """Load the guest and room dropdown options for the new form."""

    # All guests, alphabetically, for the guest dropdown.

    cursor.execute("""
        SELECT guest_id, name, email
        FROM guest
        ORDER BY name
    """)

    guests = cursor.fetchall()

    # All rooms with their type, capacity, and nightly price.

    cursor.execute("""
        SELECT
            rm.room_id,
            rm.room_number,
            rm.status,
            rt.type_name,
            rt.capacity,
            rt.base_price

        FROM room AS rm

        JOIN room_type AS rt
            ON rm.room_type_id = rt.room_type_id

        ORDER BY rm.room_number
    """)

    rooms = cursor.fetchall()

    return guests, rooms


def load_room(cursor, room_id):
    """Fetch a room with its type capacity, locking the room row."""

    # FOR UPDATE locks this room row until the transaction ends,
    # so two people cannot book the same room at the same time.

    cursor.execute(
        """
        SELECT
            rm.room_id,
            rm.room_number,
            rm.status,
            rt.capacity

        FROM room AS rm

        JOIN room_type AS rt
            ON rm.room_type_id = rt.room_type_id

        WHERE rm.room_id = %s

        FOR UPDATE OF rm
        """,
        (room_id,)
    )

    return cursor.fetchone()


def find_overlap(cursor, room_id, check_in, check_out):
    """Return an active reservation on this room that overlaps the dates."""

    # Two date ranges overlap when each one starts
    # before the other one ends.

    cursor.execute(
        """
        SELECT
            reservation_id,
            check_in_date,
            check_out_date

        FROM reservation

        WHERE room_id = %s
            AND status IN %s
            AND check_in_date < %s
            AND check_out_date > %s

        ORDER BY check_in_date
        LIMIT 1
        """,
        (room_id, ACTIVE_STATUSES, check_out, check_in)
    )

    return cursor.fetchone()


def insert_reservation(cursor, guest_id, room_id,
                       check_in, check_out, num_guests, status):
    """Insert a reservation and return its new reservation_id."""

    # reservation_id (SERIAL) and booked_at (DEFAULT
    # CURRENT_TIMESTAMP) are filled in by the database.

    cursor.execute(
        """
        INSERT INTO reservation (
            guest_id,
            room_id,
            check_in_date,
            check_out_date,
            num_guests,
            status
        )
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING reservation_id
        """,
        (guest_id, room_id, check_in, check_out, num_guests, status)
    )

    return cursor.fetchone()["reservation_id"]


def load_reservation(cursor, reservation_id, lock=False):
    """Fetch one reservation with its guest, room, and room type."""

    # Join four tables to show the full reservation details.
    # When lock is True, FOR UPDATE locks the reservation row.

    sql = """
        SELECT
            r.reservation_id,
            r.room_id,
            r.check_in_date,
            r.check_out_date,
            r.num_guests,
            r.status,
            g.name AS guest_name,
            g.email AS guest_email,
            rm.room_number,
            rm.status AS room_status,
            rt.type_name,
            rt.capacity

        FROM reservation AS r

        JOIN guest AS g
            ON r.guest_id = g.guest_id

        JOIN room AS rm
            ON r.room_id = rm.room_id

        JOIN room_type AS rt
            ON rm.room_type_id = rt.room_type_id

        WHERE r.reservation_id = %s
    """

    if lock:
        sql += " FOR UPDATE OF r"

    cursor.execute(sql, (reservation_id,))

    return cursor.fetchone()


def update_reservation(cursor, reservation_id, status, num_guests):
    """Update a reservation's status and number of guests."""

    cursor.execute(
        """
        UPDATE reservation
        SET status = %s,
            num_guests = %s
        WHERE reservation_id = %s
        """,
        (status, num_guests, reservation_id)
    )


def sync_room_status(cursor, room_id, old_status, new_status):
    """Keep the room status in sync with the guest's stay.

    Returns the room's new status, or None if the room did not change.
    """

    if new_status == old_status:
        return None

    if new_status == "checked_in":
        # Guest has arrived: the room is now occupied.
        room_status = "occupied"

    elif old_status == "checked_in":
        # Guest is no longer checked in: free the room.
        room_status = "available"

    else:
        return None

    # Never override a room that is under maintenance.

    cursor.execute(
        """
        UPDATE room
        SET status = %s
        WHERE room_id = %s
            AND status <> 'maintenance'
        """,
        (room_status, room_id)
    )

    if cursor.rowcount == 0:
        return None

    return room_status


# ---------------------------------------------------------------
# Page 1: Manage Reservations
# ---------------------------------------------------------------

@manage_bp.get("/manage")
def manage():

    created = parse_int(request.args.get("created"))
    updated = parse_int(request.args.get("updated"))
    room_note = request.args.get("room_note", "").strip()

    with get_db() as connection:

        with connection.cursor() as cursor:

            # All reservations, newest first, joined across
            # reservation, guest, room, and room_type.

            cursor.execute("""
                SELECT
                    r.reservation_id,
                    g.name AS guest_name,
                    rm.room_number,
                    rt.type_name,
                    r.check_in_date,
                    r.check_out_date,
                    r.num_guests,
                    r.status

                FROM reservation AS r

                JOIN guest AS g
                    ON r.guest_id = g.guest_id

                JOIN room AS rm
                    ON r.room_id = rm.room_id

                JOIN room_type AS rt
                    ON rm.room_type_id = rt.room_type_id

                ORDER BY r.reservation_id DESC
            """)

            rows = cursor.fetchall()

    return render_template(
        "manage.html",
        rows=rows,
        created=created,
        updated=updated,
        room_note=room_note
    )


# ---------------------------------------------------------------
# Page 2: New Reservation (INSERT)
# ---------------------------------------------------------------

@manage_bp.route("/reservations/new", methods=["GET", "POST"])
def new_reservation():

    form = request.form if request.method == "POST" else {}
    error = None

    if request.method == "POST":

        guest_id = parse_int(form.get("guest_id"))
        room_id = parse_int(form.get("room_id"))
        check_in = parse_date(form.get("check_in_date"))
        check_out = parse_date(form.get("check_out_date"))
        num_guests = parse_int(form.get("num_guests"))
        status = form.get("status", "")

        try:

            # Basic input checks. The check-out > check-in rule is
            # deliberately NOT checked here: the database enforces it.

            if None in (guest_id, room_id, check_in, check_out, num_guests):
                raise ReservationError("Please fill in every field.")

            if num_guests < 1:
                raise ReservationError(
                    "Number of guests must be at least 1."
                )

            if status not in NEW_STATUSES:
                raise ReservationError(
                    "A new reservation must be pending or confirmed."
                )

            # One transaction: get_db() commits at the end,
            # or rolls back if any exception is raised.

            with get_db() as connection:

                with connection.cursor() as cursor:

                    # Step 0: make sure the guest exists.

                    cursor.execute(
                        "SELECT 1 FROM guest WHERE guest_id = %s",
                        (guest_id,)
                    )

                    if cursor.fetchone() is None:
                        raise ReservationError("Please choose a guest.")

                    # Step 1: look up the room and its capacity.

                    room = load_room(cursor, room_id)

                    if room is None:
                        raise ReservationError("Please choose a room.")

                    if room["status"] == "maintenance":
                        raise ReservationError(
                            f"Room {room['room_number']} is under "
                            "maintenance and cannot be booked."
                        )

                    if num_guests > room["capacity"]:
                        raise ReservationError(
                            f"Room {room['room_number']} holds at most "
                            f"{room['capacity']} guest(s)."
                        )

                    # Step 2: overlap rule (only for a valid date range).

                    if check_out > check_in:

                        overlap = find_overlap(
                            cursor, room_id, check_in, check_out
                        )

                        if overlap:
                            raise ReservationError(
                                f"Room {room['room_number']} is already "
                                f"booked from {overlap['check_in_date']} "
                                f"to {overlap['check_out_date']} "
                                f"(reservation #{overlap['reservation_id']})."
                            )

                    # Steps 3 and 4: INSERT. If check-out is not after
                    # check-in, the CHECK constraint rejects it here.

                    reservation_id = insert_reservation(
                        cursor,
                        guest_id,
                        room_id,
                        check_in,
                        check_out,
                        num_guests,
                        status
                    )

            return redirect(
                url_for("manage.manage", created=reservation_id)
            )

        except ReservationError as exc:
            error = str(exc)

        except errors.CheckViolation as exc:

            # The database's CHECK constraint rejected the row.

            if exc.diag.constraint_name == "chk_reservation_dates":
                error = DATES_ERROR
            else:
                error = "The database rejected this reservation."

    # GET, or POST with an error: show the form again.

    with get_db() as connection:

        with connection.cursor() as cursor:

            guests, rooms = load_form_options(cursor)

    return render_template(
        "reservation_new.html",
        guests=guests,
        rooms=rooms,
        statuses=NEW_STATUSES,
        form=form,
        error=error
    )


# ---------------------------------------------------------------
# Page 3: Edit Reservation (UPDATE)
# ---------------------------------------------------------------

@manage_bp.route(
    "/reservations/<int:reservation_id>/edit",
    methods=["GET", "POST"]
)
def edit_reservation(reservation_id):

    form = request.form if request.method == "POST" else {}
    error = None

    if request.method == "POST":

        status = form.get("status", "")
        num_guests = parse_int(form.get("num_guests"))

        try:

            if status not in STATUSES:
                raise ReservationError("Please choose a valid status.")

            if num_guests is None or num_guests < 1:
                raise ReservationError(
                    "Number of guests must be at least 1."
                )

            # One transaction for the reservation and room updates.

            with get_db() as connection:

                with connection.cursor() as cursor:

                    # Step 1: load (and lock) the current reservation.

                    reservation = load_reservation(
                        cursor, reservation_id, lock=True
                    )

                    if reservation is None:
                        return redirect(url_for("manage.manage"))

                    # Step 2: capacity check against the room type.

                    if num_guests > reservation["capacity"]:
                        raise ReservationError(
                            f"Room {reservation['room_number']} holds "
                            f"at most {reservation['capacity']} guest(s)."
                        )

                    # Step 3: UPDATE the reservation.

                    update_reservation(
                        cursor, reservation_id, status, num_guests
                    )

                    # Step 4: keep the room status in sync.

                    room_status = sync_room_status(
                        cursor,
                        reservation["room_id"],
                        reservation["status"],
                        status
                    )

            room_note = ""

            if room_status:
                room_note = (
                    f"Room {reservation['room_number']} "
                    f"is now {room_status}."
                )

            return redirect(
                url_for(
                    "manage.manage",
                    updated=reservation_id,
                    room_note=room_note or None
                )
            )

        except ReservationError as exc:
            error = str(exc)

    # GET, or POST with an error: show the current details.

    with get_db() as connection:

        with connection.cursor() as cursor:

            reservation = load_reservation(cursor, reservation_id)

    if reservation is None:
        return redirect(url_for("manage.manage"))

    return render_template(
        "reservation_edit.html",
        reservation=reservation,
        statuses=STATUSES,
        form=form,
        error=error
    )
