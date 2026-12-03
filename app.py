from flask import Flask, request, render_template, jsonify, redirect, url_for, session, make_response, g, flash
from datetime import datetime, timedelta
import os, csv, io, time, secrets
import smtplib
from urllib.parse import urlsplit
from email.errors import HeaderParseError
from flask import abort, render_template_string
import zipfile
# from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv

from application_email import decline_mail_settings, send_decline_email
from supabase_booking import AdminAuthenticationError, BookingConfigurationError, CapacityError, StagingBookings, StagingDatabaseError

# Render injects settings through its runtime environment.
on_render = os.getenv('RENDER') == 'true'
if not on_render:
    load_dotenv()

# The isolated staging mode cannot initialize Firebase or Stripe.
staging_bookings = None
backend = os.getenv('IFTAR_BACKEND', 'firebase')
if on_render and backend != 'supabase-staging':
    raise RuntimeError('Render is configured only for the Book Iftar staging backend.')
if backend == 'supabase-staging':
    staging_bookings = StagingBookings(os.getenv('SUPABASE_URL', ''), os.getenv('SUPABASE_SECRET_KEY', ''),
                                       os.getenv('SUPABASE_PUBLISHABLE_KEY', ''))
elif backend == 'firebase':
    import stripe
    import firebase_admin
    from firebase_admin import credentials, db, storage

    cert_url = os.getenv('CERT_URL')
    cred = credentials.Certificate(cert_url)  # Replace with your JSON file path
    firebase_admin.initialize_app(cred, {
        'databaseURL': 'https://bookiftar2025-default-rtdb.firebaseio.com/',  # Replace with your database URL
        'storageBucket': 'bookiftar2025.firebasestorage.app'
    })

else:
    raise RuntimeError('Unknown Book Iftar database backend.')

# Flask app setup
app = Flask(__name__, static_folder='static')
app.secret_key = os.getenv('FLASK_SECRET_KEY') or secrets.token_hex(32)

staging_public_url = (os.getenv('APP_PUBLIC_URL') or os.getenv('RENDER_EXTERNAL_URL') or '').rstrip('/')
staging_access_password = os.getenv('STAGING_ACCESS_PASSWORD', '')
if staging_bookings and (on_render or staging_public_url):
    origin = urlsplit(staging_public_url)
    if (origin.scheme != 'https' or not origin.hostname or origin.username is not None
            or origin.path or origin.query or origin.fragment):
        raise RuntimeError('Hosted staging requires an HTTPS public origin.')
    if len(staging_access_password) < 20 or len(os.getenv('FLASK_SECRET_KEY', '')) < 32:
        raise RuntimeError('Hosted staging requires strong access and session secrets.')
    app.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_SAMESITE='Lax')
elif staging_bookings:
    staging_public_url = 'http://127.0.0.1:5051'


@app.get('/healthz')
def healthz():
    return '', 204


@app.before_request
def limit_staging_to_booking_flow():
    if staging_bookings and request.endpoint not in {
        'healthz', 'home', 'select_masjid', 'masjid_form', 'available_slots',
        'allowed_dates', 'book', 'thank_you', 'static', 'admin_login',
        'admin_logout', 'admin_dashboard', 'date_details', 'export_all_data',
        'stripe_webhook', 'stripe_return', 'register_mosque', 'company_login',
        'company_dashboard', 'application_picture', 'add_mosque', 'review_application',
        'mosque_settings', 'mosque_booking_state', 'application_review_page', 'edit_application', 'retry_decline_email',
    }:
        abort(404)
    if (staging_bookings and app.config['SESSION_COOKIE_SECURE']
            and request.endpoint not in {'healthz', 'stripe_webhook'}):
        auth = request.authorization
        if (not auth or auth.type != 'basic' or auth.username != 'staging'
                or not secrets.compare_digest((auth.password or '').encode(), staging_access_password.encode())):
            return 'Sign in to Book Iftar staging.', 401, {
                'WWW-Authenticate': 'Basic realm="Book Iftar staging", charset="UTF-8"',
                'Cache-Control': 'no-store',
            }


@app.errorhandler(BookingConfigurationError)
def staging_booking_configuration_error(error):
    if request.endpoint == 'mosque_booking_state':
        flash(str(error))
        return redirect(url_for('company_dashboard'))
    return str(error), 409


@app.errorhandler(StagingDatabaseError)
def staging_database_unavailable(_error):
    return 'The staging database is unavailable.', 503


@app.after_request
def mark_staging_preview(response):
    if staging_bookings:
        response.headers['X-Robots-Tag'] = 'noindex'
        if request.endpoint in {
            'admin_login', 'admin_dashboard', 'date_details', 'export_all_data',
            'company_login', 'company_dashboard', 'application_picture', 'add_mosque', 'mosque_settings',
            'application_review_page', 'edit_application', 'retry_decline_email',
        }:
            response.headers['Cache-Control'] = 'no-store'
    return response
# app.config['SQLALCHEMY_DATABASE_URI'] = os.getenv('DATABASE_URL', 'sqlite:///bookings.db')
# app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# db_sql = SQLAlchemy(app)

# Mosque registry and separate administrator credentials
MOSQUES = {
    'MasjidBilal': dict(name='Islamic Center of Hays County', short='Masjid Bilal', city='Kyle, Texas', theme='bilal', logo='MasjidBilal_logo.jpg'),
    'SanMarcos': dict(name='San Marcos Masjid', short='San Marcos Masjid', city='San Marcos, Texas', theme='sanmarcos', logo=None)
}

def mosque_branding(row):
    slug, settings = row['slug'], row['settings']
    default = dict(name=row['name'], short=row['name'], city=settings.get('city', ''),
                   logo=None, theme='bilal')
    mosque = MOSQUES.get(slug, default)
    return dict(mosque, name=row['name'], city=settings.get('city') or mosque['city'],
                price=settings.get('price', PRICE_PER_SLOT),
                capacity=settings.get('capacity', SLOTS_PER_DAY),
                start=settings.get('start', '2027-02-08'),
                end=settings.get('end', '2027-03-09'))


def booking_mosques():
    if not staging_bookings:
        return MOSQUES
    if 'booking_mosques' not in g:
        g.booking_mosques = {
            row['slug']: mosque_branding(row) for row in staging_bookings.active_mosques()
        }
    return g.booking_mosques


def admin_mosque(masjid):
    if not staging_bookings:
        return MOSQUES.get(masjid)
    if 'admin_mosque' not in g:
        row = staging_bookings.mosque_for_admin(masjid)
        g.admin_mosque = mosque_branding(row) if row else None
    return g.admin_mosque


@app.context_processor
def branding():
    if staging_bookings and request.endpoint in {'admin_login', 'admin_dashboard', 'date_details'}:
        masjid = request.view_args['masjid']
        return dict(mosques={masjid: admin_mosque(masjid)})
    return dict(mosques=MOSQUES if request.endpoint == 'company_dashboard' else booking_mosques())

# Local staging keeps Supabase access tokens in memory and out of browser cookies.
staging_admin_sessions = {}


def staging_admin_token():
    access = staging_admin_sessions.get(session.get('staging_admin_id'))
    if access and access[1] > time.monotonic():
        return access[0]
    raise AdminAuthenticationError


def staging_dashboard_data(masjid, date=None):
    result = {}
    for day in staging_bookings.admin_days(masjid, staging_admin_token(), date):
        slots = {}
        for booking in day['bookings']:
            donor = dict(booking['donor'])
            if booking['stripe_session_id']:
                donor.update(payment_status='Paid', stripe_session=booking['stripe_session_id'])
            for _ in range(booking['quantity']):
                slots[str(len(slots) + 1)] = donor
        result[day['booking_date']] = dict(
            slots=slots, slots_filled=len(slots), capacity=day['capacity'],
        )
    return result


@app.errorhandler(AdminAuthenticationError)
def require_staging_admin(_error):
    staging_admin_sessions.pop(session.get('staging_admin_id'), None)
    session.clear()
    return redirect(url_for('admin_login', masjid=request.view_args['masjid']))


def admin_allowed(masjid):
    if staging_bookings:
        if not admin_mosque(masjid):
            abort(404)
        return staging_bookings.admin_has_mosque(masjid, staging_admin_token())
    return masjid in MOSQUES and (session.get('role') == 'company' or
        (session.get('role') == 'mosque' and session.get('masjid') == masjid))

def login_token():
    if not session.get('login_csrf'):
        session['login_csrf'] = secrets.token_hex(32)
    return session['login_csrf']

def login_check(env_name):
    if not secrets.compare_digest(request.form.get('csrf',''), session.get('login_csrf') or secrets.token_hex(32)):
        abort(400)
    password = os.getenv(env_name)
    return bool(password and request.form.get('username') == 'admin' and
        secrets.compare_digest(request.form.get('password','').encode(), password.encode()))

@app.route('/company-login', methods=['GET','POST'])
def company_login():
    if request.method == 'POST':
        if login_check('STAGING_COMPANY_ADMIN_PASS' if staging_bookings else 'COMPANY_ADMIN_PASS'):
            session.clear()
            session['role'] = 'company'
            return redirect(url_for('company_dashboard'))
        return render_template('admin_login.html', masjid=None, csrf=login_token(), error='Invalid credentials')
    return render_template('admin_login.html', masjid=None, csrf=login_token())

@app.get('/company-dashboard')
def company_dashboard():
    if session.get('role') != 'company':
        return redirect(url_for('company_login'))
    if staging_bookings:
        applications = {
            row['id']: dict(row['details'], status=row['status'], decline_reason=row['decline_reason'],
                            decline_email_status=row['decline_email_status'])
            for row in staging_bookings.applications()
        }
        existing_mosques = staging_bookings.company_mosques()
        return render_template('company_dashboard.html', applications=applications,
                               existing_mosques=existing_mosques, csrf=login_token(), staging_review=True)
    return render_template('company_dashboard.html', applications=db.reference('mosque_applications').get() or {}, configurations=db.reference('mosque_configurations').get() or {}, csrf=login_token())

# Ensure upload directory exists
UPLOAD_FOLDER = 'static/uploads'
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# Slots calculation helper
def slots_booked(date):
    ref = db.reference('bookings')
    bookings = ref.order_by_child('date').equal_to(date).get()
    total_slots = sum(booking['quantity'] for booking in bookings.values())
    return total_slots if total_slots else 0

# Routes
@app.route('/')
def home():
    return render_template('home.html')

@app.route('/select-masjid', methods=['GET'])
def select_masjid():
    masjid = request.args.get('masjid')
    if masjid not in booking_mosques():
        return redirect(url_for('home'))
    return redirect(url_for('masjid_form', masjid=masjid))

@app.route('/masjid/<masjid>')
def masjid_form(masjid):
    if masjid not in booking_mosques():
        abort(404)
    try:
        # Debugging log
        print(f"Masjid: {masjid}")
        
        # Render the form.html template, passing the masjid variable
        return render_template('form.html', masjid=masjid, stripe_enabled=STRIPE_ENABLED, mosque=booking_mosques()[masjid], staging=bool(staging_bookings))
    except Exception as e:
        # Log the error and return a generic error message
        print(f"Error rendering form.html for masjid: {masjid}. Error: {e}")
        return "An error occurred while rendering the form.", 500



from datetime import datetime

@app.route('/available-slots/<masjid>', methods=['GET'])
def available_slots(masjid):
    if masjid not in booking_mosques():
        abort(404)
    date = request.args.get('date')
    if not date:
        return jsonify({"status": "error", "message": "Date is required."})

    if staging_bookings:
        if not iso_booking_date(date):
            return jsonify(status='error', message='Invalid date format.'), 400
        days = staging_bookings.days(masjid, date)
        if not days:
            return jsonify(status='error', message='This date is not open in staging.'), 404
        day = days[0]
        occupied = sum(booking['quantity'] for booking in day['bookings'])
        return jsonify(status='success', available_slots=max(0, day['capacity'] - occupied))

    try:
        # Validate the date
        booking_date = datetime.strptime(date, "%Y-%m-%d")
        start_date = datetime(2027, 2, 8)
        end_date = datetime(2027, 3, 9)
        valid_days = [4, 5, 6]  # Friday, Saturday, Sunday

        if not (start_date <= booking_date <= end_date) or booking_date.weekday() not in valid_days:
            return jsonify({"status": "error", "message": "Selected date is not valid for this masjid."})
    except ValueError:
        return jsonify({"status": "error", "message": "Invalid date format."})

    # Fetch data from Firebase
    year = date.split('-')[0]
    ref = day_ref(masjid, date)
    data = reconcile(ref) if STRIPE_ENABLED else ref.get()

    # If the date doesn't exist, default to the daily capacity
    available_slots = SLOTS_PER_DAY
    if data:
        available_slots = max(0, SLOTS_PER_DAY - len(slot_map(data)) - sum(h['quantity'] for h in (data.get('holds') or {}).values()))

    return jsonify({"status": "success", "available_slots": available_slots})


import uuid

PRICE_PER_SLOT = 250
SLOTS_PER_DAY = 20
STRIPE_PUBLIC = os.getenv('STRIPE_PUBLISHABLE_KEY', '')
stripe_secret = os.getenv('STRIPE_SECRET_KEY', '')
stripe_webhook_secret = os.getenv('STRIPE_WEBHOOK_SECRET', '')
if staging_bookings:
    STRIPE_ENABLED = stripe_secret.startswith('sk_test_') and stripe_webhook_secret.startswith('whsec_')
    if STRIPE_ENABLED:
        import stripe

        stripe.api_key = stripe_secret
else:
    stripe.api_key = stripe_secret
    STRIPE_ENABLED = stripe.api_key.startswith('sk_test_') and STRIPE_PUBLIC.startswith('pk_test_')
BOOKINGS_ROOT = 'stripe_test_bookings' if STRIPE_ENABLED else 'bookings'

def slot_map(data):
    raw = (data or {}).get('slots') or {}
    if isinstance(raw, list):
        raw = {str(i): v for i, v in enumerate(raw) if v}
    return {str(k): v for k, v in raw.items() if v}

def day_ref(masjid, date):
    return db.reference(f'{BOOKINGS_ROOT}/{masjid}/2027/{date}')

def iso_booking_date(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d').strftime('%Y-%m-%d') == value
    except (ValueError, TypeError):
        return False


def valid_date(date):
    try:
        d = datetime.strptime(date, '%Y-%m-%d')
        return d.strftime('%Y-%m-%d') == date and datetime(2027,2,8) <= d <= datetime(2027,3,9) and d.weekday() in (4,5,6)
    except (ValueError, TypeError):
        return False

def reserve(ref, quantity, donor=None, hold=None):
    def change(data):
        data = data or {}
        slots = slot_map(data)
        holds = data.get('holds') or {}
        occupied = len(slots) + sum(h['quantity'] for h in holds.values())
        if occupied + quantity > SLOTS_PER_DAY:
            raise CapacityError()
        if hold:
            holds[hold['id']] = hold
        else:
            free = [str(i) for i in range(1, SLOTS_PER_DAY+1) if str(i) not in slots]
            for k in free[:quantity]:
                slots[k] = donor
        data.update(slots=slots, holds=holds, slots_filled=len(slots), slots_remaining=SLOTS_PER_DAY-len(slots)-sum(h['quantity'] for h in holds.values()))
        return data
    return ref.transaction(change)

def settle(checkout):
    meta = checkout.metadata.to_dict()
    date, token = meta.get('date'), meta.get('booking_id')
    masjid = meta.get('masjid', 'MasjidBilal')
    if not staging_bookings and masjid not in MOSQUES:
        raise ValueError('Invalid mosque')
    date_allowed = iso_booking_date(date) if staging_bookings else valid_date(date)
    if not date_allowed or not token or checkout.livemode:
        raise ValueError('Invalid checkout')
    if staging_bookings:
        if meta.get('environment') != 'book-iftar-staging':
            return
        if checkout.status == 'complete' and checkout.payment_status == 'paid':
            if checkout.currency != 'usd':
                raise ValueError('Currency mismatch')
            staging_bookings.settle_checkout(token, checkout.id, checkout.amount_total)
        elif checkout.status == 'expired':
            staging_bookings.release_checkout(token, checkout.id)
        return
    ref = day_ref(masjid, date)
    def change(data):
        data = data or {}
        holds = data.get('holds') or {}
        slots = slot_map(data)
        hold = holds.get(token)
        if not hold:
            return data
        if hold.get('session_id') not in (None, checkout.id):
            raise ValueError('Session mismatch')
        if checkout.status == 'complete' and checkout.payment_status == 'paid':
            if checkout.amount_total != hold['amount'] or checkout.currency != 'usd':
                raise ValueError('Amount mismatch')
            free = [str(i) for i in range(1,SLOTS_PER_DAY+1) if str(i) not in slots]
            if len(free) < hold['quantity']:
                raise CapacityError()
            donor = dict(hold['donor'], payment_status='Paid (test)', stripe_session=checkout.id, stripe_payment_intent=checkout.payment_intent, payment_total_cents=hold['amount'])
            for k in free[:hold['quantity']]:
                slots[k] = donor
        elif checkout.status != 'expired':
            return data
        holds.pop(token, None)
        data.update(slots=slots, holds=holds, slots_filled=len(slots), slots_remaining=SLOTS_PER_DAY-len(slots)-sum(h['quantity'] for h in holds.values()))
        return data
    ref.transaction(change)

def reconcile(ref):
    data = ref.get() or {}
    for hold in (data.get('holds') or {}).values():
        if hold.get('session_id'):
            try:
                checkout = stripe.checkout.Session.retrieve(hold['session_id'])
                if checkout.status in ('complete','expired'):
                    settle(checkout)
            except Exception:
                app.logger.warning('Stripe reservation reconciliation failed')
    return ref.get() or {}

@app.post('/stripe-webhook')
def stripe_webhook():
    if not STRIPE_ENABLED or not stripe_webhook_secret:
        abort(503)
    try:
        event = stripe.Webhook.construct_event(request.get_data(), request.headers.get('Stripe-Signature',''), stripe_webhook_secret)
    except (ValueError, stripe.SignatureVerificationError):
        abort(400)
    if event.type in ('checkout.session.completed','checkout.session.expired'):
        checkout = event.data.object
        if not staging_bookings or checkout.metadata.to_dict().get('environment') == 'book-iftar-staging':
            settle(checkout)
    return '', 200

@app.get('/stripe-return')
def stripe_return():
    if not STRIPE_ENABLED:
        abort(404)
    checkout = stripe.checkout.Session.retrieve(request.args.get('session_id',''))
    if checkout.metadata.to_dict().get('booking_id') != session.get('stripe_booking_id'):
        abort(403)
    settle(checkout)
    if checkout.payment_status == 'paid' and checkout.status == 'complete':
        return render_template('thank_you.html', masjid=checkout.metadata.to_dict().get('masjid','MasjidBilal'))
    return 'Payment not confirmed. Please contact the masjid if you need help.', 409

def start_checkout(masjid, date, quantity, donor):
    if not STRIPE_ENABLED:
        abort(503)
    price = booking_mosques()[masjid]["price"] if staging_bookings else PRICE_PER_SLOT
    base = quantity * price * 100
    amount = ( (base + 30)*1000 + 970 ) // 971 if request.form.get('cover_fee') == 'yes' else base
    if staging_bookings:
        return start_staging_checkout(masjid, date, quantity, donor, amount)
    token = uuid.uuid4().hex
    ref = day_ref(masjid, date)
    hold = dict(id=token, quantity=quantity, amount=amount, donor=donor, created=int(time.time()))
    reserve(ref, quantity, hold=hold)
    # Release only definitively rejected requests; retain uncertain payments.
    try:
        checkout = stripe.checkout.Session.create(
            ui_mode='embedded_page', mode='payment', allowed_payment_method_types=['card'],
            line_items=[dict(price_data=dict(currency='usd', unit_amount=amount, product_data=dict(name=f'Iftar sponsorship: {quantity} slot(s), {date}')), quantity=1)],
            customer_email=donor['email'], metadata=dict(date=date, booking_id=token, masjid=masjid),
            expires_at=int(time.time())+3600,
            return_url=url_for('stripe_return', _external=True)+'?session_id={CHECKOUT_SESSION_ID}',
            idempotency_key=token)
    except stripe.StripeError as exc:
        status = getattr(exc, 'http_status', None)
        app.logger.error('Stripe checkout rejected: type=%s status=%s code=%s param=%s request_id=%s',
                         type(exc).__name__, status, getattr(exc, 'code', None),
                         getattr(exc, 'param', None), getattr(exc, 'request_id', None))
        if status in (400, 401, 402, 403, 404):
            def release(data):
                data = data or {}
                holds = data.get('holds') or {}
                current = holds.get(token)
                if current and not current.get('session_id'):
                    holds.pop(token)
                    data.update(holds=holds, slots_filled=len(slot_map(data)),
                                slots_remaining=SLOTS_PER_DAY-len(slot_map(data))-sum(h['quantity'] for h in holds.values()))
                return data
            ref.transaction(release)
        raise
    def attach_session(data):
        if data:
            data['session_id'] = checkout.id
        return data
    ref.child('holds').child(token).transaction(attach_session)
    session['stripe_booking_id'] = token
    return render_template_string("""<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"><link rel="stylesheet" href="{{ url_for('static',filename='styles.css') }}"><script src="https://js.stripe.com/endive/stripe.js"></script></head><body><main class="form-container"><h1>Complete your sponsorship</h1><p>Stripe test mode. No real charge.</p><div id="checkout"></div><p id="error" role="alert"></p></main><script>
    (async()=>{try{const stripe=Stripe({{ key|tojson }});const checkout=await stripe.createEmbeddedCheckoutPage({fetchClientSecret:async()=>{{ client_secret|tojson }}});checkout.mount('#checkout');}catch(e){document.getElementById('error').textContent='Unable to load checkout. Please contact the masjid.';}})();
    </script></body></html>""", key=STRIPE_PUBLIC, client_secret=checkout.client_secret)

def start_staging_checkout(masjid, date, quantity, donor, amount):
    days = staging_bookings.days(masjid, date)
    if not days:
        abort(404)
    booking_id = staging_bookings.reserve(days[0]['mosque_id'], date, quantity, donor, amount)
    try:
        checkout = stripe.checkout.Session.create(
            mode='payment',
            allowed_payment_method_types=['card'],
            line_items=[dict(price_data=dict(
                currency='usd', unit_amount=amount,
                product_data=dict(name=f'Book Iftar staging: {quantity} slot(s)'),
            ), quantity=1)],
            metadata=dict(date=date, booking_id=booking_id, masjid=masjid, environment='book-iftar-staging'),
            expires_at=int(time.time()) + 3600,
            success_url=staging_public_url + '/stripe-return?session_id={CHECKOUT_SESSION_ID}',
            cancel_url=staging_public_url + url_for('masjid_form', masjid=masjid),
            idempotency_key=booking_id,
        )
    except stripe.StripeError as error:
        status = getattr(error, 'http_status', None)
        app.logger.warning(
            'Stripe staging checkout rejected: type=%s status=%s code=%s parameter=%s request_id=%s',
            type(error).__name__, status, getattr(error, 'code', None),
            getattr(error, 'param', None), getattr(error, 'request_id', None),
        )
        # Keep the hold when Stripe might have accepted the request.
        if status in (400, 401, 402, 403, 404):
            staging_bookings.release_checkout(booking_id)
        raise
    staging_bookings.attach_checkout(booking_id, checkout.id)
    session['stripe_booking_id'] = booking_id
    return redirect(checkout.url, code=303)


@app.route('/book/<masjid>', methods=['POST'])
def book(masjid):
    if masjid not in booking_mosques():
        abort(404)

    # Retrieve form data
    date = request.form['date']
    year = date.split('-')[0]
    try:
        quantity = int(request.form['quantity'])
    except (ValueError, KeyError):
        abort(400)
    max_quantity = 500 if staging_bookings else SLOTS_PER_DAY
    if not 1 <= quantity <= max_quantity:
        return jsonify(status='error', message=f'Select between 1 and {max_quantity} slots.'), 400
    name = request.form['name']
    phone = request.form['phone']
    email = request.form['email'].strip()
    payment_method = request.form['payment_method']
    payment_proof = request.files.get('payment-proof')
    if not staging_bookings and masjid == 'SanMarcos' and (not STRIPE_ENABLED or payment_method != 'CreditCard'):
        abort(403)

    date_allowed = iso_booking_date(date) if staging_bookings else valid_date(date)
    if not date_allowed or payment_method not in ('CreditCard','Zelle','Venmo','Cash','Check'):
        abort(400)
    donor = dict(name=name, phone=phone, email=email, payment_method=payment_method)
    if staging_bookings:
        donor = {'name': 'Staging Test Donor', 'email': 'iftar-test@example.com',
                 'phone': '555-0100', 'payment_method': payment_method}
        if payment_proof:
            return 'File uploads are disabled in staging.', 400
        if payment_method != 'CreditCard':
            days = staging_bookings.days(masjid, date)
            if not days:
                abort(404)
            try:
                staging_bookings.reserve(days[0]['mosque_id'], date, quantity, donor)
            except CapacityError:
                return 'Not enough slots available.', 409
            return render_template('thank_you.html', masjid=masjid)

    if payment_method == 'CreditCard':
        try:
            return start_checkout(masjid, date, quantity, donor)
        except CapacityError:
            return 'Not enough slots available.', 409
        except stripe.StripeError:
            app.logger.warning('Stripe checkout creation failed')
            return 'Checkout could not be started. Contact the masjid.', 503

    # Upload payment proof to Firebase Storage
    proof_url = None
    if payment_proof:
        try:
            unique_filename = f"{masjid}/{year}/{date}/{uuid.uuid4()}_{payment_proof.filename}"
            bucket = storage.bucket()
            blob = bucket.blob(unique_filename)
            blob.upload_from_file(payment_proof, content_type=payment_proof.content_type)
            # Keep new proof uploads private; admin access requires a later signed URL flow.
            proof_url = None
        except Exception as e:
            return jsonify({"status": "error", "message": f"Failed to upload payment proof: {str(e)}"})

    donor.update(payment_proof=proof_url, payment_status='Unverified')
    try:
        reserve(day_ref(masjid,date), quantity, donor=donor)
    except CapacityError:
        return 'Not enough slots available.', 409

    # Render thank you page
    return render_template('thank_you.html', masjid=masjid)

@app.route('/thank-you')
def thank_you():
    return render_template('thank_you.html')

@app.route('/admin-login/<masjid>', methods=['GET', 'POST'])
def admin_login(masjid):
    if not admin_mosque(masjid):
        abort(404)
    if staging_bookings:
        error = None
        if request.method == 'POST':
            if not secrets.compare_digest(request.form.get('csrf', ''), session.get('login_csrf') or secrets.token_hex(32)):
                abort(400)
            try:
                auth = staging_bookings.sign_in_admin(request.form.get('username', '').strip(),
                                                      request.form.get('password', ''))
                token = auth['access_token']
                if staging_bookings.admin_has_mosque(masjid, token):
                    now = time.monotonic()
                    for key, (_, expires_at) in list(staging_admin_sessions.items()):
                        if expires_at <= now:
                            staging_admin_sessions.pop(key, None)
                    staging_admin_sessions.pop(session.get('staging_admin_id'), None)
                    session.clear()
                    session_id = secrets.token_urlsafe(32)
                    staging_admin_sessions[session_id] = (token, now + auth['expires_in'])
                    session['staging_admin_id'] = session_id
                    return redirect(url_for('admin_dashboard', masjid=masjid))
            except AdminAuthenticationError:
                pass
            error = 'Sign-in failed or this account has no access to this mosque.'
        return render_template('admin_login.html', masjid=masjid, csrf=login_token(),
                               error=error, staging_login=True)
    if request.method == 'POST':
        env = 'BILAL_ADMIN_PASS' if masjid == 'MasjidBilal' else 'SANMARCOS_ADMIN_PASS'
        if login_check(env):
            session.clear()
            session['role'] = 'mosque'
            session['masjid'] = masjid
            return redirect(url_for('admin_dashboard', masjid=masjid))
        return render_template('admin_login.html', masjid=masjid, csrf=login_token(), error='Invalid credentials')
    return render_template('admin_login.html', masjid=masjid, csrf=login_token())

@app.route('/admin-logout')
def admin_logout():
    staging_admin_sessions.pop(session.get('staging_admin_id'), None)
    session.clear()
    return redirect('/')

@app.route('/admin-dashboard/<masjid>', methods=['GET'])
def admin_dashboard(masjid):
    if not admin_allowed(masjid):
        return redirect(f'/admin-login/{masjid}')

    year = "2027"  # Update dynamically if needed
    dates_data = (staging_dashboard_data(masjid) if staging_bookings
                  else db.reference(f'{BOOKINGS_ROOT}/{masjid}/{year}').get())

    date_summary = []
    if dates_data:
        for date, data in dates_data.items():
            date_summary.append({
                "date": date,
                "slots_filled": data["slots_filled"],
                "slots_remaining": max(0, data.get("capacity", SLOTS_PER_DAY) - data["slots_filled"]),
                "total_donated": data["slots_filled"] * admin_mosque(masjid).get("price", PRICE_PER_SLOT)
            })

    return render_template('admin_dashboard.html', masjid=masjid, date_summary=date_summary)

@app.route('/admin-dashboard/<masjid>/details', methods=['GET'])
def date_details(masjid):
    if not admin_allowed(masjid):
        return redirect(f'/admin-login/{masjid}')

    # Get the date from query parameters
    date = request.args.get('date')
    if not (iso_booking_date(date) if staging_bookings else valid_date(date)):
        return redirect(f'/admin-dashboard/{masjid}')

    # Firebase reference for the selected date
    year = date.split('-')[0]
    data = (staging_dashboard_data(masjid, date).get(date) if staging_bookings
            else db.reference(f'{BOOKINGS_ROOT}/{masjid}/{year}/{date}').get())

    # Debugging output


    # Ensure data exists and has the correct structure
    if not data or "slots" not in data :
        return render_template(
            'date_details.html',
            masjid=masjid,
            date=date,
            donors=[],
            message="No slots booked for this date."
        )

    # Extract donor details from slots
    donors = []
    for slot_number, details in slot_map(data).items():
        if details:  # Only process booked slots
            donors.append({
                "slot": slot_number,
                "name": details.get("name", "N/A"),
                "phone": details.get("phone", "N/A"),
                "email": details.get("email", "N/A"),
                "payment_method": details.get("payment_method", "N/A"),
                "payment_status": details.get("payment_status", "Unverified"),
                "stripe_session": details.get("stripe_session", ""),
                "payment_proof": details.get("payment_proof", None)  # Link to proof if available
            })

    # Debugging output


    # Render template with donor data
    return render_template('date_details.html', masjid=masjid, date=date, donors=donors)

import csv
import zipfile
import io
from flask import send_file

@app.route('/admin-dashboard/<masjid>/export-all', methods=['GET'])
def export_all_data(masjid):
    # Ensure admin is logged in
    if not admin_allowed(masjid):
        return redirect(f'/admin-login/{masjid}')

    # Reference for all dates under the masjid
    data = (staging_dashboard_data(masjid) if staging_bookings
            else db.reference(f'{BOOKINGS_ROOT}/{masjid}/2027').get())

    if not data:
        return jsonify({"status": "error", "message": "No data available for export."})

    # Prepare data for CSVs
    summary_rows = [["Date", "Slots Filled", "Slots Remaining", "Total Donated"]]
    detailed_rows = [["Date", "Slot", "Name", "Phone", "Email", "Payment Method", "Payment Proof"]]

    for date, details in data.items():
        slots_filled = details.get("slots_filled", 0)
        slots_remaining = max(0, details.get("capacity", SLOTS_PER_DAY) - slots_filled)
        total_donated = slots_filled * admin_mosque(masjid).get("price", PRICE_PER_SLOT)

        # Add to summary CSV
        summary_rows.append([date, slots_filled, slots_remaining, total_donated])

        # Add detailed data for each slot
        if "slots" in details:
            for slot_number, slot_data in slot_map(details).items():
                if slot_data:  # Only include booked slots
                    detailed_rows.append([
                        date,
                        slot_number,
                        slot_data.get("name", "N/A"),
                        slot_data.get("phone", "N/A"),
                        slot_data.get("email", "N/A"),
                        slot_data.get("payment_method", "N/A"),
                        slot_data.get("payment_proof", "N/A")
                    ])

    # Create in-memory files for the CSVs
    summary_file = io.StringIO()
    detailed_file = io.StringIO()

    # Write CSV content
    csv.writer(summary_file).writerows(summary_rows)
    csv.writer(detailed_file).writerows(detailed_rows)

    # Create a ZIP file with both CSVs
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w") as zip_file:
        zip_file.writestr("summary.csv", summary_file.getvalue())
        zip_file.writestr("detailed.csv", detailed_file.getvalue())

    # Set ZIP buffer for download
    zip_buffer.seek(0)
    return send_file(
        zip_buffer,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"{masjid}_export_all_data.zip"
    )




@app.route('/allowed-dates/<masjid>', methods=['GET'])
def allowed_dates(masjid):
    if masjid not in booking_mosques():
        abort(404)
    if staging_bookings:
        dates = [day['booking_date'] for day in staging_bookings.days(masjid)]
        return jsonify(status='success', dates=dates)

    # Define the allowed date range and days
    start_date = datetime(2027, 2, 8)
    end_date = datetime(2027, 3, 9)
    valid_days = [4, 5, 6]  # Friday, Saturday, Sunday

    # Generate valid dates
    dates = []
    current_date = start_date
    while current_date <= end_date:
        if current_date.weekday() in valid_days:
            dates.append(current_date.strftime('%Y-%m-%d'))
        current_date += timedelta(days=1)

    return jsonify({"status": "success", "dates": dates})



# Mosque onboarding: private applications and inactive configurations.
def company_required():
    if session.get('role') != 'company':
        abort(403)

def onboarding_csrf():
    if not secrets.compare_digest(request.form.get('csrf',''), session.get('login_csrf') or secrets.token_hex(32)):
        abort(400)

MOSQUE_FIELDS = ('name', 'address', 'city', 'state', 'zip', 'country', 'website',
                 'representative', 'position', 'email', 'phone', 'theme', 'notes')


def mosque_details(required_fields):
    data = {key: request.form.get(key, '').strip()[:1000] for key in MOSQUE_FIELDS}
    if (not all(data[key] for key in required_fields)
            or (data['email'] and '@' not in data['email'])):
        abort(400)
    return data


def sponsorship_price():
    try:
        price = int(request.form.get('price', '250'))
    except ValueError:
        abort(400)
    if not 1 <= price <= 100000:
        abort(400)
    return price


def booking_schedule():
    try:
        capacity = int(request.form.get('capacity', '20'))
        first_day = request.form.get('start', '2027-02-08')
        last_day = request.form.get('end', '2027-03-09')
        start, end = [datetime.strptime(day, '%Y-%m-%d') for day in (first_day, last_day)]
        days = [int(day) for day in request.form.getlist('days')]
    except ValueError:
        abort(400)
    if (not 1 <= capacity <= 500 or not 0 <= (end - start).days <= 366
            or not days or any(day not in range(7) for day in days)):
        abort(400)
    return dict(capacity=capacity, start=first_day, end=last_day, days=days)


def mosque_application():
    return dict(mosque_details(('name', 'address', 'city', 'representative', 'email', 'phone')),
                price=sponsorship_price(), **booking_schedule())


@app.route('/register-mosque', methods=['GET','POST'])
def register_mosque():
    if request.method == 'GET':
        return render_template('mosque_registration.html', csrf=login_token(), company=False)
    request.max_content_length = 27 * 1024 * 1024
    onboarding_csrf()
    if request.form.get('authorized') != 'yes':
        abort(400)
    data = mosque_application()
    key = str(uuid.uuid4()) if staging_bookings else uuid.uuid4().hex
    pictures = []
    files = request.files.getlist('pictures')
    if len(files) > 5:
        abort(400)
    for f in files:
        if not f.filename:
            continue
        raw = f.read(5*1024*1024+1)
        if len(raw)>5*1024*1024:
            abort(413)
        if raw.startswith(b'\x89PNG\r\n\x1a\n'):
            mime = 'image/png'
        elif raw.startswith(b'\xff\xd8\xff'):
            mime = 'image/jpeg'
        else:
            abort(400)
        path = 'mosque_applications/'+key+'/'+uuid.uuid4().hex
        pictures.append((path, raw, mime))
    uploads = []
    if staging_bookings:
        try:
            for path, raw, mime in pictures:
                staging_bookings.upload_picture(path, raw, mime)
                uploads.append(path)
        except StagingDatabaseError:
            for path in uploads:
                try:
                    staging_bookings.delete_picture(path)
                except StagingDatabaseError:
                    app.logger.warning('Could not remove an unfinished staging application upload')
            raise
        staging_bookings.submit_application(key, dict(data, pictures=uploads))
    else:
        for path, raw, mime in pictures:
            storage.bucket().blob(path).upload_from_string(raw, content_type=mime)
            uploads.append(path)
        data.update(status='pending', created=int(time.time()), pictures=uploads)
        db.reference('mosque_applications/'+key).set(data)
    return render_template('mosque_registration.html', submitted=True)

@app.get('/company/application/<key>/picture/<int:index>')
def application_picture(key,index):
    company_required()
    data = (staging_bookings.application(staging_uuid(key)) if staging_bookings
            else db.reference('mosque_applications/'+key).get() or {})
    paths = data.get('pictures') or []
    if not 0 <= index < len(paths):
        abort(404)
    if staging_bookings:
        raw, mime = staging_bookings.private_picture(paths[index])
        if len(raw) > 5 * 1024 * 1024 or mime not in {'image/png', 'image/jpeg'}:
            abort(404)
        return send_file(io.BytesIO(raw), mimetype=mime, as_attachment=True,
                         download_name='mosque-picture.' + ('png' if mime == 'image/png' else 'jpg'))
    blob = storage.bucket().blob(paths[index])
    blob.reload()
    return send_file(io.BytesIO(blob.download_as_bytes()),mimetype=blob.content_type,as_attachment=True,download_name='mosque-picture.'+('png' if blob.content_type=='image/png' else 'jpg'))

@app.route('/company/add-mosque', methods=['GET','POST'])
def add_mosque():
    company_required()
    if request.method == 'GET':
        return render_template('mosque_registration.html',csrf=login_token(),company=True)
    onboarding_csrf()
    data = mosque_application()
    data.update(status='inactive', payment_verified=False)
    if staging_bookings:
        staging_bookings.save_configuration(data['name'], data)
    else:
        db.reference('mosque_configurations').push(data)
    return redirect(url_for('company_dashboard'))

def staging_application_record(key):
    company_required()
    if not staging_bookings:
        abort(404)
    key = staging_uuid(key)
    application = staging_bookings.application_record(key)
    if not application:
        abort(404)
    return key, application


@app.get('/company/application/<key>')
def application_review_page(key):
    key, application = staging_application_record(key)
    return render_template('application_review.html', key=key, application=application,
                           csrf=login_token(), email_configured=bool(decline_mail_settings()))


@app.route('/company/application/<key>/edit', methods=['GET', 'POST'])
def edit_application(key):
    key, application = staging_application_record(key)
    if application['status'] != 'pending':
        abort(409)
    details = application['details']
    if request.method == 'POST':
        onboarding_csrf()
        updated = dict(details, **mosque_application())
        updated['notification_email'] = details.get('notification_email') or details['email']
        if not staging_bookings.edit_application(key, updated):
            abort(409)
        return redirect(url_for('application_review_page', key=key))
    return render_template('mosque_registration.html', data=details, company=True,
                           csrf=login_token(), review_key=key)


def deliver_decline_email(key):
    settings = decline_mail_settings()
    if not settings:
        return
    application = staging_bookings.application_record(key)
    if not application or not staging_bookings.change_decline_email_state(key, 'pending', 'sending'):
        return
    try:
        send_decline_email(settings, key, application['details'], application['decline_reason'])
    except (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused, ValueError, HeaderParseError) as error:
        app.logger.warning('Decline email rejected: %s', type(error).__name__)
        staging_bookings.change_decline_email_state(key, 'sending', 'pending')
    except (smtplib.SMTPException, OSError) as error:
        # A disconnect can occur after the receiving server accepted the message.
        app.logger.warning('Decline email delivery uncertain: %s', type(error).__name__)
    else:
        staging_bookings.change_decline_email_state(key, 'sending', 'sent')


@app.post('/company/application/<key>/retry-email')
def retry_decline_email(key):
    key, _ = staging_application_record(key)
    onboarding_csrf()
    deliver_decline_email(key)
    return redirect(url_for('application_review_page', key=key))


@app.post('/company/application/<key>/<decision>')
def review_application(key,decision):
    company_required()
    onboarding_csrf()
    if decision not in ('approve','reject'):
        abort(400)
    if staging_bookings:
        key = staging_uuid(key)
        reason = request.form.get('reason', '').strip() if decision == 'reject' else None
        if decision == 'reject' and not 1 <= len(reason) <= 2000:
            abort(400, 'Enter a decline reason of 1 to 2,000 characters.')
        if not staging_bookings.review_application(key, decision, reason):
            abort(409)
        if decision == 'reject':
            deliver_decline_email(key)
        return redirect(url_for('application_review_page', key=key))
    ref = db.reference('mosque_applications/'+key)
    data = ref.get()
    if not data or data.get('status') != 'pending':
        abort(409)
    if decision == 'approve':
        db.reference('mosque_configurations/'+key).set(dict(data,status='inactive',payment_verified=False))
    ref.update({'status':'approved' if decision=='approve' else 'rejected'})
    return redirect(url_for('company_dashboard'))

def staging_uuid(key):
    try:
        return str(uuid.UUID(key))
    except ValueError:
        abort(404)


@app.post('/company/mosque/<key>/bookings')
def mosque_booking_state(key):
    company_required()
    if not staging_bookings:
        abort(404)
    onboarding_csrf()
    setting = request.form.get('booking_state')
    if setting not in {'open', 'closed'}:
        abort(400)
    if not staging_bookings.set_booking_state(staging_uuid(key), setting == 'open'):
        abort(404)
    flash('Bookings opened.' if setting == 'open' else 'Bookings closed.')
    return redirect(url_for('company_dashboard'))


@app.route('/company/mosque/<key>/settings',methods=['GET','POST'])
def mosque_settings(key):
    company_required()
    if staging_bookings:
        key = staging_uuid(key)
        mosque = staging_bookings.configuration(key)
        if not mosque:
            abort(404)
        settings = mosque['settings']
        if request.method == 'POST':
            onboarding_csrf()
            updates = mosque_details(('name', 'city'))
            if not mosque['active']:
                updates['price'] = sponsorship_price()
                if 'capacity' in settings or request.form.get('replace_schedule') == 'yes':
                    updates.update(booking_schedule())
            if not staging_bookings.save_configuration(
                updates['name'], dict(settings, **updates), key, active=mosque['active'],
            ):
                abort(409, 'The booking status changed. Open settings again before saving.')
            flash('Mosque settings saved.')
            return redirect(url_for('company_dashboard'))
        dates = staging_bookings.configuration_days(key)
        defaults = mosque_branding(mosque)
        if dates:
            defaults.update(
                start=dates[0]['booking_date'], end=dates[-1]['booking_date'],
                capacity=max(day['capacity'] for day in dates),
                days=sorted({datetime.fromisoformat(day['booking_date']).weekday() for day in dates}),
            )
        details = dict(defaults, **settings)
        details['name'] = mosque['name']
        return render_template('mosque_settings.html', csrf=login_token(), mosque=mosque,
                               data=details, booking_days=dates, fields=MOSQUE_FIELDS)
    ref = db.reference('mosque_configurations/'+key)
    data = ref.get()
    if not data:
        abort(404)
    if request.method == 'POST':
        onboarding_csrf()
        updated = mosque_application()
        ref.update(updated)
        return redirect(url_for('company_dashboard'))
    return render_template('mosque_registration.html',csrf=login_token(),company=True,data=data)

if __name__ == '__main__':
    if staging_bookings:
        app.run(host='127.0.0.1', port=5051, debug=False, load_dotenv=False)
    else:
        app.run(debug=False)

