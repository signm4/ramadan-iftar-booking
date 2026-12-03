"""Server-side access to the Book Iftar staging database."""

import json
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4


class CapacityError(Exception):
    pass


class StagingDatabaseError(Exception):
    pass


class BookingConfigurationError(Exception):
    pass


class AdminAuthenticationError(Exception):
    pass


class StagingBookings:
    def __init__(self, url, key, publishable_key=""):
        target = urlsplit(url)
        if (
            target.scheme != "https"
            or target.netloc != "yuxtqktswknbzzetugmw.supabase.co"
            or target.path not in ("", "/")
            or target.query
            or target.fragment
            or not key.startswith("sb_secret_")
        ):
            raise RuntimeError("Set SUPABASE_URL to Book Iftar staging and provide its server secret key.")
        self.url = url.rstrip("/")
        self.publishable_key = publishable_key
        self.key = key

    def _request(self, path, params=None, payload=None, *, admin_token=None, sign_in=False, method=None, returning=False):
        url = self.url + ("/auth/v1/" if sign_in else "/rest/v1/") + path
        headers = {"Content-Type": "application/json"}
        if returning:
            headers["Prefer"] = "return=representation"
        if sign_in or admin_token is not None:
            if not self.publishable_key.startswith("sb_publishable_"):
                raise StagingDatabaseError("Staging admin access needs a publishable key.")
            headers["apikey"] = self.publishable_key
            if admin_token is not None:
                if not admin_token:
                    raise AdminAuthenticationError
                headers["Authorization"] = "Bearer " + admin_token
        else:
            headers["apikey"] = self.key
        if params:
            url += "?" + urlencode(params)
        data = json.dumps(payload).encode() if payload is not None else None
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=10) as response:
                body = response.read()
                return json.loads(body) if body else None
        except HTTPError as error:
            if (sign_in and error.code in (400, 401, 403)) or (admin_token and error.code in (401, 403)):
                raise AdminAuthenticationError from None
            try:
                details = json.load(error)
            except ValueError:
                details = {}
            if details.get("code") == "P0001" and details.get("message") == "Not enough slots available":
                raise CapacityError from None
            if details.get("code") == "22023":
                message = details.get("message")
                if message in {
                    "Booking date is unavailable", "The schedule has no booking dates",
                    "Daily capacity is below existing reservations", "Save a valid schedule before opening bookings",
                }:
                    raise BookingConfigurationError(message) from None
            raise StagingDatabaseError from None
        except (OSError, ValueError):
            raise StagingDatabaseError from None

    def days(self, slug, date=None):
        params = {
            "select": "mosque_id,booking_date,capacity,mosques!inner(),bookings(quantity)",
            "mosques.slug": "eq." + slug,
            "mosques.active": "eq.true",
            "bookable": "eq.true",
            "bookings.status": "in.(held,confirmed)",
            "order": "booking_date",
        }
        if date is not None:
            params["booking_date"] = "eq." + date
        return self._request("booking_days", params=params)

    def reserve(self, mosque_id, date, quantity, donor, amount_cents=None):
        return self._request("rpc/reserve_iftar", payload={
            "p_mosque_id": mosque_id, "p_date": date, "p_quantity": quantity, "p_donor": donor,
            "p_amount_cents": amount_cents,
        })

    def attach_checkout(self, booking_id, session_id):
        self._request("rpc/attach_iftar_checkout", payload={
            "p_booking_id": booking_id, "p_session_id": session_id,
        })

    def settle_checkout(self, booking_id, session_id, amount_cents):
        self._request("rpc/settle_iftar", payload={
            "p_booking_id": booking_id, "p_session_id": session_id, "p_amount_cents": amount_cents,
        })

    def release_checkout(self, booking_id, session_id=None):
        self._request("rpc/release_iftar", payload={
            "p_booking_id": booking_id, "p_session_id": session_id,
        })

    def sign_in_admin(self, email, password):
        return self._request("token", params={"grant_type": "password"},
                             payload={"email": email, "password": password}, sign_in=True)

    def admin_has_mosque(self, slug, token):
        return bool(self._request("mosques", params={"select": "id", "slug": "eq." + slug},
                                  admin_token=token))

    def admin_days(self, slug, token, date=None):
        params = {
            "select": "booking_date,capacity,mosques!inner(),bookings(quantity,donor,amount_cents,stripe_session_id)",
            "mosques.slug": "eq." + slug,
            "bookings.status": "eq.confirmed",
            "bookings.order": "created_at,id",
            "order": "booking_date",
        }
        if date:
            params["booking_date"] = "eq." + date
        return self._request("booking_days", params=params, admin_token=token)

    def applications(self):
        return self._request("mosque_applications", params={
            "select": "id,details,status,decline_reason,decline_email_status", "order": "created_at.desc,id",
        })

    def submit_application(self, application_id, details):
        self._request("mosque_applications", payload={
            "id": application_id, "details": details,
        })

    def review_application(self, application_id, decision, reason=None):
        return self._request("rpc/decide_mosque_application", payload={
            "p_application_id": application_id, "p_decision": decision, "p_reason": reason,
        })

    def active_mosques(self):
        return self._request("mosques", params={
            "select": "slug,name,settings", "active": "eq.true", "order": "name,slug",
        })

    def mosque_for_admin(self, slug):
        rows = self._request("mosques", params={
            "select": "slug,name,settings", "slug": "eq." + slug,
        })
        return rows[0] if rows else None

    def set_booking_state(self, mosque_id, active):
        return self._request("rpc/set_mosque_booking_state", payload={
            "p_mosque_id": mosque_id, "p_active": active,
        })

    def company_mosques(self):
        return self._request("mosques", params={
            "select": "id,slug,name,settings,active", "order": "name,id",
        })

    def configuration(self, mosque_id):
        rows = self._request("mosques", params={
            "select": "id,slug,name,settings,active", "id": "eq." + mosque_id,
        })
        return rows[0] if rows else None

    def configuration_days(self, mosque_id):
        return self._request("booking_days", params={
            "select": "booking_date,capacity", "mosque_id": "eq." + mosque_id,
            "bookable": "eq.true", "order": "booking_date",
        })

    def save_configuration(self, name, settings, mosque_id=None, *, active=False):
        payload = {"name": name, "settings": settings}
        if mosque_id is None:
            payload["slug"] = "mosque-" + str(uuid4())
            self._request("mosques", payload=payload)
        else:
            return bool(self._request("mosques", params={"id": "eq." + mosque_id, "active": "eq." + str(active).lower()},
                                      payload=payload, method="PATCH", returning=True))

    def application_record(self, application_id):
        rows = self._request("mosque_applications", params={
            "select": "details,status,decline_reason,decline_email_status", "id": "eq." + application_id,
        })
        return rows[0] if rows else None

    def edit_application(self, application_id, details):
        return bool(self._request("mosque_applications", params={
            "id": "eq." + application_id, "status": "eq.pending",
        }, payload={"details": details}, method="PATCH", returning=True))

    def change_decline_email_state(self, application_id, previous, new):
        return bool(self._request("mosque_applications", params={
            "id": "eq." + application_id, "status": "eq.rejected",
            "decline_email_status": "eq." + previous,
        }, payload={"decline_email_status": new}, method="PATCH", returning=True))

    def application(self, application_id):
        rows = self._request("mosque_applications", params={
            "select": "details", "id": "eq." + application_id,
        })
        return rows[0]["details"] if rows else {}

    def _storage(self, path, *, data=None, content_type=None, method=None):
        url = self.url + "/storage/v1/object/iftar-private-uploads/" + quote(path, safe="/")
        headers = {"apikey": self.key}
        if content_type:
            headers["Content-Type"] = content_type
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=15) as response:
                return response.read(5 * 1024 * 1024 + 1), response.headers.get_content_type()
        except OSError:
            raise StagingDatabaseError from None

    def upload_picture(self, path, raw, mime):
        self._storage(path, data=raw, content_type=mime)

    def private_picture(self, path):
        return self._storage(path)

    def delete_picture(self, path):
        self._storage(path, method="DELETE")
